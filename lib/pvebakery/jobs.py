"""pvebakery.jobs: which node runs the jobs (runner.check), a job's record anywhere in the cluster, the
run lock, and the cluster's state files.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time

from pvebakery import common, config, instance, pipeline, pve, times

TIMER_RUNS = {"daily": "daily run", "summary": "weekly summary"}   # the timers' runs, as their alerts name them


def not_runner(cmd):
    """True (and says so) if this node mustn't run <cmd>: only the runner writes anything (is_runner). The daily and
    summary timers on another node exit 0 quietly; anything else asked of a node that isn't the runner exits 1. If
    the check can't tell (it failed, crashed or timed out), that could be the runner itself failing silently: the
    daily run and the summary alert then, as they do when no runner is configured at all."""
    why = is_runner()
    if why:
        print(f"{config.LOG_PREFIX}: {why}; not running {cmd} here", file=sys.stderr)
        if cmd in ("daily", "summary") and why.startswith(("can't tell", "no runner")):
            common.slack(f":x: image pipeline's {TIMER_RUNS[cmd]} on {pve.here()} didn't run: {why}", alert=True)
    return bool(why)


NO_RUNNER = "no runner configured: set runner.node (or runner.check) in pvebakery.yaml"


def is_runner():
    """None if this node is the runner, else why not. runner.node: this node's name (pve.here) is that one.
    runner.check (RUNNER_CHECK): exit 0 is this node, exit 1 not this node, anything else "can't tell". Fails closed:
    neither set means no node is the runner, and a check that can't tell means not this one ("can't tell": not_runner
    alerts from the daily run). With NOT_RUNNER (runner.no_line) only a single stderr line matching it is a plain no,
    unless it names this node as the holder (the runner itself may be failing); any other exit-1 text is "can't tell".
    A check command that isn't on this node is "can't tell" too: a typo in its path on every node would otherwise leave
    the cluster without a runner and nothing alerting."""
    if config.RUNNER_NODE:
        return None if pve.here() == config.RUNNER_NODE else f"{config.RUNNER_NODE} is the runner (runner.node)"
    if not config.RUNNER_CHECK:
        return NO_RUNNER
    if not os.path.exists(config.RUNNER_CHECK[0]):
        return f"can't tell if this node is the runner (no {config.RUNNER_CHECK[0]} here)"
    try:
        p = subprocess.run(list(config.RUNNER_CHECK), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"can't tell if this node is the runner ({type(e).__name__}: {e})"
    lines = p.stderr.strip().splitlines()
    if config.NOT_RUNNER is None and p.returncode == 1:
        return (lines[0] if lines else f"{config.RUNNER_CHECK[0]}: not the runner")[:300]
    m = config.NOT_RUNNER.fullmatch(lines[0]) if p.returncode == 1 and len(lines) == 1 else None
    if m and m.group(1) != m.group(2):   # the check ran and said no
        return lines[0]
    if p.returncode == 1:
        return f"can't tell if this node is the runner ({(lines[-1] if lines else 'check exit 1, no message')[:300]})"
    return None if p.returncode == 0 else f"can't tell if this node is the runner (check exit {p.returncode})"


# ---- a job anywhere in the cluster --------------------------------------------------------------------------------
# run.lock serialises the image jobs on one node. A job also writes CLUSTER_LIB/run.json (node, pid, what, started), so
# a node that became the runner while the old runner was still up and busy never starts a build or refresh beside one
# still running there: the run.json of another node that's online, younger than job_stale_after(), counts as the lock
# held. One that can't be written (no quorum) fails the job before it starts. JOB_MAX is jobs.max_minutes. The record
# is written once the lock is held, but the unit's start limit (units.job_start_min: JOB_MAX plus the lock's wait)
# counts from the unit's start, so a job that got the lock at once may run JOB_MAX + LOCK_WAIT past its record's start:
# the record counts as held for all of that and for the unit's stop limit after it, in which systemd lets a refresh's
# put-back finish (job_stale_after). A job run by hand, outside the units, has no such limit: its record still goes
# stale then.
JOB_MAX = config.CFG["jobs.max_minutes"] * 60
STOP_LIMIT = (-(-instance.PUT_BACK_WORST // 60) + 2) * 60   # the units' TimeoutStopSec: no put-back killed half done


def job_stale_after():
    """Seconds after its start that another node's run record stops counting as a job: the unit's whole start limit
    (JOB_MAX plus the lock's wait) and its stop limit."""
    return JOB_MAX + pipeline.LOCK_WAIT + STOP_LIMIT


def other_job():
    """The node another image job runs on, or None. A run.json that can't be read counts as held (fails closed)."""
    try:
        with open(os.path.join(config.CLUSTER_LIB, "run.json"), encoding="utf-8") as f:
            j = json.load(f)
        node, started = j["node"], float(j["started"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown (run.json unreadable)"
    if node == pve.here() or time.time() - started > job_stale_after():
        return None
    try:
        online, _ = pve.online_nodes()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return node
    return node if node in online else None


def mark_job(what):
    common.write_json(os.path.join(config.CLUSTER_LIB, "run.json"),
               {"node": pve.here(), "pid": os.getpid(), "what": what, "started": time.time()})


def clear_job():
    """Removes run.json if it's still this job's mark (node and pid): after a takeover past job_stale_after() another
    node's may be there, and that one stays."""
    path = os.path.join(config.CLUSTER_LIB, "run.json")
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
        mine = (pve.here(), os.getpid())
        if not isinstance(j, dict) or (j.get("node"), j.get("pid")) != mine:
            return
        os.remove(path)
    except FileNotFoundError:
        pass
    except ValueError:   # unreadable: not provably ours, left (it expires: job_stale_after)
        print(f"{config.LOG_PREFIX}: {path} unreadable, left as it is", file=sys.stderr)
    except OSError as e:   # read-only without quorum: it expires (job_stale_after), and this node's own never blocks it
        print(f"{config.LOG_PREFIX}: {config.CLUSTER_LIB}/run.json not removed ({e})", file=sys.stderr)


def lock_holder():
    """Who holds this node's run.lock, from run.json (a job marks it once it has the lock): "<what> since HH:MMZ"
    (YYYY-MM-DDTHH:MMZ when it isn't today, UTC). Only this node's mark names the holder: another node's (a
    takeover's leftover) says nothing about this lock, so it, a missing or unreadable one, or distribute in the
    moment before it marks, reads "an unmarked job"."""
    try:
        with open(os.path.join(config.CLUSTER_LIB, "run.json"), encoding="utf-8") as f:
            j = json.load(f)
        if j["node"] != pve.here():
            return "an unmarked job"
        at = datetime.datetime.fromtimestamp(float(j["started"]), times.UTC)
        since = times.stamp(at, "%H:%M" if at.date() == times.utc_now().date() else times.MINUTE)
        return f"{j['what']} since {since}"
    except (OSError, ValueError, KeyError, TypeError):
        return "an unmarked job"


def take_lock(lock, job, label):
    """run.lock (the open file <lock>) and run.json for <job> ("build hello", "refresh"). Returns None once it holds
    both; otherwise why <label> didn't start, printed and posted as a routine notification with the holder, so a job
    that gives up is never silent; the caller's next run or the daily run starts it again. A stop by systemd before
    it holds both (`stopped` is the caller's SIGTERM handler) is a "not started" too, never recorded in the state,
    and a mark it may already have written is cleared (clear_job removes only this job's own: node and pid). Fails
    closed: without the lock and the mark nothing runs."""
    def attempt():
        end = time.monotonic() + pipeline.LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    return f"still locked after {pipeline.LOCK_WAIT} s, by {lock_holder()}"
                time.sleep(5)
        other = other_job()
        if other:
            return f"an image job runs on {other}"
        try:
            mark_job(job)
        except OSError as e:   # no quorum: nothing in the cluster could record the job either
            return f"{config.CLUSTER_LIB}/run.json not written ({e})"
        return None

    try:
        why = attempt()
    except instance.BuildFailed:   # stopped() before it held both, perhaps inside mark_job after its write
        clear_job()
        why = f"systemd stopped it while it waited for run.lock (held by {lock_holder()})"
    if why:
        print(f"{config.LOG_PREFIX}: {why}; {label} not started", file=sys.stderr)
        common.slack(f":warning: image pipeline: {label} not started on {pve.here()}: {why}; the caller's next run "
              f"or daily run starts it again", alert=False)
    return why


# The library's small state files, in CLUSTER_LIB.
CLUSTER_FILES = ("state.json", "parents.json", "guests.json", "daily.json")


def cluster_state(log=print):
    """True when CLUSTER_LIB has the library state. With none anywhere (a new cluster) it starts empty. A node
    holding manifests or a local state file while the cluster has none is refused: the cluster's copy is lost, and
    starting from none would call every pipeline never built and empty the warm pool."""
    if os.path.exists(os.path.join(config.CLUSTER_LIB, "state.json")):
        return True
    local = [f for f in CLUSTER_FILES if os.path.exists(os.path.join(config.LIB, f))]
    if local or (os.path.isdir(os.path.join(config.LIB, "images")) and os.listdir(os.path.join(config.LIB, "images"))):
        log(f"storage: {config.LIB} has {', '.join(local) or 'manifests'} but {config.CLUSTER_LIB} has no state.json: "
            f"not started empty (FAILED)")
        return False
    try:
        common.write_json(os.path.join(config.CLUSTER_LIB, "state.json"), {})
    except OSError as e:
        log(f"storage: {config.CLUSTER_LIB}/state.json not written: FAILED: {e}")
        return False
    log(f"storage: no image library state anywhere: {config.CLUSTER_LIB} starts empty")
    return True
