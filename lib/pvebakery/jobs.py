"""pvebakery.jobs: which node runs the jobs (runner.check), a job's record anywhere in the cluster, the
run lock (its line of waiting jobs: waiting.py), and the cluster's state files.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import datetime
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

from pvebakery import common, config, instance, pipeline, pve, times, waiting

TIMER_RUNS = {"daily": "daily run", "summary": "weekly summary"}   # the timers' runs, as their alerts name them


def not_runner(cmd):
    """True (and says so) if this node mustn't run <cmd>: only the runner writes anything (is_runner). The daily and
    summary timers on another node exit 0 quietly; anything else asked of a node that isn't the runner exits 1. If
    the check can't tell (it failed, crashed or timed out), that could be the runner itself failing silently: the
    daily run and the summary alert then, as they do when no runner is configured at all."""
    why = is_runner()
    if why and cmd in TIMER_RUNS and why.startswith(("can't tell", "no runner")):
        common.slack(f":x: image pipeline's {TIMER_RUNS[cmd]} on {pve.here()} didn't run: {why}", alert=True)
    elif why:
        print(f"{config.LOG_PREFIX}: {why}; not running {cmd} here", file=sys.stderr)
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


LOCK_POLL = 5   # seconds between a waiting job's tries


def repeatable(state_path=None):
    """Whether this job's unit would do the same: the site config's tree and the cluster's own state, not another
    --root or --state."""
    return config.TREE == os.path.abspath(config.CFG["tree"]) and state_path in (None, config.STATE)


def take_lock(lock, job, label, restart=True, windows=()):
    """run.lock (the open file <lock>) and run.json for <job> ("build hello", "refresh"). Returns None once it holds
    both; otherwise why <label> didn't start, posted as a routine notification with the holder, so a job that gives up
    is never silent.

    Jobs take the lock in the order they came (waiting.queue_order; <windows>: a refresh's guests' refreshWindows). One
    that gives up after LOCK_WAIT stays in the line and is started again when the lock frees, if its unit can repeat it
    (<restart>). A stop by systemd before it holds both (`stopped` is the caller's SIGTERM handler) is a "not started"
    too, never recorded in the state, and a mark it may already have written is cleared (clear_job removes only this
    job's own: node and pid); it stays in line only if the node is going down. Ctrl-C leaves the line. Fails closed:
    without the lock and the mark nothing runs, and a job that waited runs only if this node is still the runner and
    its place still its own, so one the new runner took over never runs twice.

    Once it has given up, SIGTERM is ignored (the caller puts its own handler back): a job that finishes now may restart
    this one's unit (waiting.queue_start) while this process still exits, and that stop is no failure to alert about. A
    stop during its last try for the lock is taken for one too, so an operator's landing just then leaves it in line."""
    key = job if restart else f"{job} #{os.getpid()}"
    end = time.monotonic() + pipeline.LOCK_WAIT
    joined = waited = said = unplaced = False
    given_up = None   # why, once told and out of the line's live jobs

    def say(why, then=None):
        nonlocal said
        then = then or ("it's in line, and starts when the lock is free or at the next daily run" if joined and restart
                        else "the caller's next run or daily run starts it again")
        if said:   # posted once
            print(f"{config.LOG_PREFIX}: {why}; {label} not started; {then}", file=sys.stderr)
        else:
            common.slack(f":warning: image pipeline: {label} not started on {pve.here()}: {why}; {then}", alert=False)
        said = True
        return why

    def ignore_stop():
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    def join():
        """In line, if the file can be written; without quorum it waits with no place, and mark_job refuses it."""
        nonlocal joined, unplaced
        if not joined:
            try:
                waiting.queue_join(key, windows, restart)
                joined = True
            except OSError as e:
                if not unplaced:   # once, not at each try
                    print(f"{config.LOG_PREFIX}: {label} waits without a place in line ({e})", file=sys.stderr)
                unplaced = True

    def try_lock():
        """True with run.lock held and nobody before this job in line."""
        if waiting.queue_ahead(key):
            return False
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if waiting.queue_ahead(key):   # it came while this one took the lock
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
        return True

    def wait():
        """None with the lock held, else why not."""
        nonlocal waited
        while not try_lock():
            waited = True
            join()
            if time.monotonic() > end:
                ahead = waiting.queue_ahead(key)
                if ahead and not waiting.queue_running():
                    return f"not its turn after {pipeline.LOCK_WAIT} s: {ahead} goes first"
                return f"still locked after {pipeline.LOCK_WAIT} s, by {lock_holder()}"
            time.sleep(LOCK_POLL)
        return None

    def claim():
        """None with run.json written and the place in line given up, else why not. run.lock is held."""
        if joined:
            waiting.queue_mine(key)
        else:   # straight to the lock: another process may be waiting to run the same job
            waiting.queue_free(key)
        why = is_runner() if waited else None
        if why:
            return why
        other = other_job()
        if other:
            join()
            return f"an image job runs on {other}"
        try:
            mark_job(job)
        except OSError as e:   # no quorum: nothing in the cluster could record the job either
            return f"{config.CLUSTER_LIB}/run.json not written ({e})"
        try:
            waiting.queue_drop(key)
        except OSError as e:   # left in line it would run again
            clear_job()
            return f"{waiting.queue_path()} not written ({e})"
        return None

    try:
        why = wait()
        if why:
            # Told first, then out of the line's live jobs, then one last try: a job that finishes from here on starts
            # this one again (finish_job), and one that finished before that has freed the lock.
            say(why)
            if joined:
                waiting.queue_give_up(key)
                given_up = why
            if not joined or not restart or not try_lock():
                ignore_stop()
                return why
            given_up = None
            waiting.queue_take_back(key)
            print(f"{config.LOG_PREFIX}: the lock is free after all; {label} starts", file=sys.stderr)
        why = claim()
        if why:
            say(why)
            ignore_stop()
            waiting.queue_give_up(key)
        return why
    except waiting.Displaced as e:   # by its own unit, started again, perhaps: the restart's stop is on its way.
        # Ignored before say(), not after: raised in here it would be the caller's "systemd stopped the run" alert. A
        # notify command inherits that, within its own timeout.
        ignore_stop()
        return say(str(e), "that run does it")
    except OSError as e:   # the line can't be read or written: nor could run.json
        ignore_stop()
        return say(f"{waiting.queue_path()}: {e}")
    except instance.BuildFailed:   # stopped() before it held both, perhaps inside mark_job after its write
        clear_job()
        if given_up:   # already told, and its place kept for a restart, whose stop this is
            return given_up
        why = f"systemd stopped it while it waited for run.lock (held by {lock_holder()})"
        if waiting.queue_shutdown():
            leave_line(key, stay=True)
            return say(why)
        leave_line(key, stay=False)
        return say(why, "it left the line: the next daily run starts it if it's due")
    except KeyboardInterrupt:
        clear_job()
        leave_line(key, stay=False)
        raise


def leave_line(key, stay):
    """A stopped job's place: kept to be started again (<stay>) or given up. Best effort: without quorum the entry
    stays, and is started again."""
    try:
        if stay:
            waiting.queue_give_up(key)
        else:
            waiting.queue_mine(key)
            waiting.queue_drop(key)
    except waiting.Displaced:
        pass
    except OSError as e:
        print(f"{config.LOG_PREFIX}: {waiting.queue_path()} not written ({e}); {key} may start again", file=sys.stderr)


def finish_job(lock, done=None):
    """The end of a job that held run.lock (the open file <lock>): run.json cleared, the lock freed, and the jobs that
    gave up waiting for it started again. <done>: this job's own key, whose entry (the same job, asked for again while
    it ran, and given up) goes: it has just run, and its unit, still active, couldn't be started. The line is looked at
    before the lock is freed, so none behind goes first, and after, for a job that gave up in between
    (take_lock's last try finds the lock free, or this finds the job)."""
    clear_job()
    try:
        start_waiting(done=done)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
    start_waiting(done=done)


def start_waiting(only=None, done=None):
    """waiting.queue_start on the runner: another node's jobs in line are the new runner's to start."""
    try:
        if not waiting.queue_read():
            return []
    except OSError as e:
        print(f"{config.LOG_PREFIX}: {waiting.queue_path()}: {e}; no waiting job started", file=sys.stderr)
        return []
    why = is_runner()
    if why:
        print(f"{config.LOG_PREFIX}: {why}; the jobs waiting for the lock are left to it", file=sys.stderr)
        return []
    return waiting.queue_start(only, done)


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
