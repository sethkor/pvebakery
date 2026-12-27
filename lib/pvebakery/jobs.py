"""pvebakery.jobs: which node runs the jobs (runner.check), a job's record anywhere in the cluster, the
locks (their line of waiting jobs: waiting.py), and the cluster's state files.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import datetime
import fcntl
import os
import signal
import subprocess
import sys
import time

from pvebakery import cluster, common, config, instance, pipeline, pve, room, times, waiting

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
# Two kinds of lock. A build's, for its whole run, is a slot (one of MAX_BUILDS) and its recipe: that many builds at a
# time, each of another recipe, so a recipe's build numbers and records are one build's. The library lock is
# for whatever changes the images, their records or a guest: a refresh, distribute and restore-image hold it for their
# whole run, a build from when it publishes. So a refresh runs beside builds, but never beside another job that changes
# the same things.
#
# On one node each is a file lock in LIB (JobLock), freed with its process. Across nodes it's the job's entry in
# run.json (cluster.py), checked and written in one step under the cluster's mutex: a node that became the runner while
# the old runner was still up and busy never starts a job beside one still running there that needs the same lock. An
# entry that can't be written (no quorum) fails the job before it starts.
#
# An entry counts until its process is known to have ended (verdict). When that can't be asked, it counts for
# job_stale_after(): a build unit's start limit (job_limit), then its stop limit, in which systemd lets a refresh's
# put-back finish.
JOB_MAX = config.CFG["jobs.max_minutes"] * 60
MAX_BUILDS = config.CFG["jobs.max_builds"]
PUBLISH_TIME = 3600   # seconds a build's unit has left after the longest wait for the library: to copy its image to the
#                       other nodes (distribution.DISTRIBUTE_BUDGET, 15 minutes), prune, and refresh its own guests
STOP_LIMIT = (-(-instance.PUT_BACK_WORST // 60) + 2) * 60   # the units' TimeoutStopSec: no put-back killed half done
UNREADABLE = "unknown (run.json unreadable)"   # a node's name in the messages, when there's none to give
ASK_TIMEOUT = 30   # seconds to ask another node about a job's process
DOWN_GRACE = 30   # seconds a node must stay down before its jobs stop counting: a pve-cluster restart takes a few
DOWN_POLL = 2
DOWN_KNOWN = 600   # seconds without a look after which a node known to be down gets that grace again
ASK_AGAIN = 60   # seconds before a build that waits for the library asks the other nodes again


def job_limit(build):
    """Seconds a job's unit may run (its TimeoutStartSec): the wait for its lock and JOB_MAX; a <build>'s also has its
    wait for the library (take_library), which may begin when JOB_MAX is up, and PUBLISH_TIME after that; and with more
    than one build at a time, its wait for room beside another (room.take_room), which JOB_MAX leaves out."""
    beside = room.ROOM_WAIT if MAX_BUILDS > 1 else 0
    return pipeline.LOCK_WAIT + JOB_MAX + (beside + pipeline.LOCK_WAIT + PUBLISH_TIME if build else 0)


def job_stale_after():
    """Seconds after its start that a job on another node stops counting when that node can't say whether it still
    runs: a build unit's whole start limit and its stop limit."""
    return job_limit(build=True) + STOP_LIMIT


def job_key(e):
    """What tells one entry of run.json from any other."""
    return e["node"], e.get("proc"), e["started"] if e.get("proc") is None else None


def my_key():
    return pve.here(), waiting.queue_proc(os.getpid()), None


def verdict(e, online, stale=True, silent=None):
    """Whether the job of run.json entry <e> still runs: "live", "dead" or "unknown" (its node is offline, or can't be
    asked, or this one's /proc can't be read). <online>: the nodes to ask, None for none. An entry with no proc is
    v0.14.0's or older: one here is over, as such a job holds the gate no newer one gets past (JobLock), and one
    elsewhere counts until it's stale. <stale> False: one that can't be asked about stays "unknown", however old.
    <silent>: a set of nodes not asked again, to which one that doesn't answer is added."""
    if e["node"] == pve.here():
        return waiting.proc_here(e["proc"]) if e.get("proc") else "dead"
    stale = stale and time.time() - e["started"] > job_stale_after()
    if not e.get("proc"):
        return "dead" if stale else "live"
    got = ask_node(e) if online and e["node"] in online and e["node"] not in (silent or ()) else "unknown"
    if got == "unknown" and silent is not None:
        silent.add(e["node"])
    return "dead" if got == "unknown" and stale else got


def ask_node(e):
    """verdict() of entry <e> from its own node, over the nodes' root SSH."""
    argv = ["cat", "/proc/sys/kernel/random/boot_id", f"/proc/{e['proc'].split()[1]}/stat"]
    try:
        text = pve.run_on(e["node"], argv, timeout=ASK_TIMEOUT)
    except subprocess.CalledProcessError as x:   # the process is gone: cat exits 1, the boot id printed all the same
        text = (x.output or "") if x.returncode == 1 else ""
    except (subprocess.TimeoutExpired, OSError, ValueError):
        text = ""
    return waiting.proc_verdict(e["proc"], text)


def nodes_up():
    """(up, down) by pve.cluster_members, as sets; (None, none) when that can't be read."""
    try:
        members = pve.cluster_members()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError,
            AttributeError):
        return None, set()
    return {n for n, up in members.items() if up}, {n for n, up in members.items() if not up}


# {node: when it was last seen down (time.monotonic())}, for each that stayed down for a whole DOWN_GRACE
LONG_DOWN = {}


def wait_down(nodes):
    """Waits up to DOWN_GRACE for the down <nodes>, all together, and returns those that came back; None when the
    membership can't be read meanwhile. The others go into LONG_DOWN."""
    back, end = set(), time.monotonic() + DOWN_GRACE
    while nodes - back and time.monotonic() < end:
        time.sleep(DOWN_POLL)
        up, down = nodes_up()
        if up is None:
            return None
        back |= nodes - down
    LONG_DOWN.update(dict.fromkeys(nodes - back, time.monotonic()))
    return back


def look(entries):
    """(dead, away): the job_keys of <entries> whose job is over, and of those whose node is down (nodes_up), doesn't
    answer when asked, and stays down for DOWN_GRACE.

    A node whose pve-cluster service restarts is down too for a few seconds, with its jobs running. Asking alone can't
    tell: root's authorized_keys there is a link into its /etc/pve, which is gone meanwhile, so it refuses the SSH. Once
    it's back it's asked again. A job on a node that is up but can't be asked, or that the cluster doesn't name, is
    neither dead nor away: it counts until it's stale. So does every job when the membership can't be read.

    It may take a while, so it's never called under the mutex: a node that doesn't answer is asked once, for ASK_TIMEOUT
    at most, and one grace serves all the nodes that are down. This process then neither asks a node that stayed down
    nor waits for it again, until it's seen up or wasn't looked at for DOWN_KNOWN."""
    up, down = nodes_up() if any(e["node"] != pve.here() for e in entries) else (None, set())
    now = time.monotonic()
    for n in list(LONG_DOWN) if up is not None else ():
        if n in down and now - LONG_DOWN[n] <= DOWN_KNOWN:
            LONG_DOWN[n] = now
        else:
            del LONG_DOWN[n]
    dead, away, lost, silent = set(), set(), [], set(LONG_DOWN)
    for e in entries:
        got = verdict(e, None if up is None else up | down, silent=silent)
        if got == "dead":
            dead.add(job_key(e))
        elif e["node"] != pve.here() and e["node"] in down and (got == "unknown" or not e.get("proc")):
            lost.append(e)   # v0.14.0's has no process to ask about
    back = wait_down({e["node"] for e in lost} - LONG_DOWN.keys())
    if back is None:
        return dead, away
    silent = set()
    for e in lost:
        if e["node"] not in back:
            away.add(job_key(e))
        elif verdict(e, back, silent=silent) == "dead":
            dead.add(job_key(e))
    return dead, away


def conflict(entries, recipe, library):
    """The first of <entries> a job can't run beside, or None. <recipe>: a build's, which can't run beside one of the
    same recipe, or beside MAX_BUILDS others; <library>: it needs the library. An entry with no proc (v0.14.0's or
    older) is a job that holds everything, and a build whose entry isn't `owned` (v0.15.0's) runs beside no other: its
    clean-up takes any instance with the build tag for a leftover."""
    builds = 0
    for e in entries:
        if not e.get("proc") or (library and e.get("library")):
            return e
        if recipe and e.get("recipe"):
            builds += 1
            if e["recipe"] == recipe or not e.get("owned") or builds >= MAX_BUILDS:
                return e
    return None


def other_job():
    """The node another node's job runs on, whatever it holds, or None. A run.json that can't be read counts as a job
    (fails closed); an offline node's job doesn't."""
    try:
        entries = cluster.run_entries(again=True)
    except (OSError, ValueError):
        return UNREADABLE
    dead, away = look(entries)
    return next((e["node"] for e in entries if e["node"] != pve.here() and job_key(e) not in dead | away), None)


def mark_job(what, recipe=None, slot=1):
    """This process's entry in run.json: a build of <recipe> in <slot> (JobLock.take), or with none a job that holds the
    library from its start.
    None once written, else the node of a job it can't run beside, checked in the same step. Entries whose job is over
    go. An offline node's job doesn't stand in the way, but its entry stays until it's stale: it may run on, cut off.
    Raises OSError when it can't be written.

    The caller has this node's locks for it (JobLock.take), so no other job that held one of them stands in its way,
    whatever run.json says: one that has let go of them may still be alive, posting to Slack, its entry not cleared (a
    stop, no quorum)."""
    me = {"node": pve.here(), "pid": os.getpid(), "proc": waiting.queue_proc(os.getpid()), "what": what,
          "recipe": recipe, "library": recipe is None, "started": time.time(), "owned": True}
    if recipe:
        me["slot"] = slot

    def let_go(e):
        """Whether entry <e>, of a job on this node, is of one that has let go of a lock this one now holds. A build
        with no slot is v0.15.0's: it held build.lock (JobLock)."""
        if e["node"] != pve.here() or bool(e.get("recipe")) != bool(recipe):
            return False
        return not recipe or "slot" not in e or e["slot"] == slot or e["recipe"] == recipe
    try:
        dead, away = look(cluster.run_entries(again=True))

        def add(entries):
            entries[:] = [e for e in entries if job_key(e) not in dead and job_key(e) != my_key() and not let_go(e)]
            # A build counts the ones here too: those in other slots
            other = conflict([e for e in entries if job_key(e) not in away and (recipe or e["node"] != pve.here())],
                             recipe, recipe is None)
            if other:
                return other["node"]
            entries.append(me)
            return None
        return cluster.change_run(add)
    except ValueError:
        return UNREADABLE


def change_mine(change):
    """<change> on this process's own entry, and a list of the others. Raises Superseded when it's gone: another node
    judged this job over and may have started it again. Raises as cluster.change_run does."""
    def alter(entries):
        mine = next((e for e in entries if job_key(e) == my_key()), None)
        if mine is None:
            raise instance.Superseded("publish", "run record", f"this run's entry in {cluster.run_path()} is gone: "
                                      "another node took it for dead")
        return change(mine, [e for e in entries if e is not mine])
    return cluster.change_run(alter)


def name_parent(file):
    """Records that this build uses parent <file>, before it looks whether the file is there: from then on no lifecycle
    deletes it (distribution.drop_parent). Returns the job_keys of the builds on the same node that named it before: one
    of them may be downloading it (room.wait_parent)."""
    def name(mine, others):
        mine.update(parent=file)
        return {job_key(e) for e in others if e.get("parent") == file and e.get("on") == mine.get("on")}
    return change_mine(name)


def clear_job():
    """This process's entry in run.json goes, and the file with the last one."""
    def drop(entries):
        entries[:] = [e for e in entries if job_key(e) != my_key()]
    try:
        cluster.change_run(drop)
    except ValueError:   # unreadable: not provably ours, left
        print(f"{config.LOG_PREFIX}: {cluster.run_path()} unreadable, left as it is", file=sys.stderr)
    except OSError as e:   # read-only without quorum: this process gone, the entry counts for nothing (verdict)
        print(f"{config.LOG_PREFIX}: {cluster.run_path()} not changed ({e})", file=sys.stderr)


def since(e):
    """When entry <e>'s job started: "HH:MMZ", with the date when it isn't today (UTC)."""
    at = datetime.datetime.fromtimestamp(e["started"], times.UTC)
    return times.stamp(at, "%H:%M" if at.date() == times.utc_now().date() else times.MINUTE)


def lock_holder(kind=None, anywhere=False, recipe=None):
    """Who holds this node's <kind> lock ("build", "library"; None: any), from run.json: "<what> since HH:MMZ"; never
    this process. Builds fill the slots together, so for "build" it's all of them, or the one of <recipe> alone, and for
    None every job. One that holds the library goes before a build that only waits for it. <anywhere>: with none here, a
    job on another node ("<what> on <node> since …"). With none, or none readable, "an unmarked job"."""
    def holds(e):
        """0: it holds the lock, 1: it's next, None: neither."""
        if not e.get("proc") or kind is None or (e.get("recipe") if kind == "build" else e.get("library")):
            return 0
        return 1 if kind == "library" and e.get("phase") == "publish" else None
    try:
        found = [(e["node"] != pve.here(), holds(e), e) for e in cluster.run_entries(again=True)
                 if job_key(e) != my_key() and holds(e) is not None and (anywhere or e["node"] == pve.here())]
        if found:
            found.sort(key=lambda f: (f[1], f[0]))
            if kind == "library":
                found = found[:1]
            elif kind == "build":
                same = [f for f in found if recipe and f[2].get("recipe") == recipe]
                found = same[:1] or [f for f in found if f[0] == found[0][0]][:MAX_BUILDS]
            return ", ".join(f"{e['what']}{' on ' + e['node'] if away else ''} since {since(e)}"
                             for away, _, e in found)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return "an unmarked job"


def running():
    """{job: "running since <time>"} of the jobs running on any node, for the dry run and the weekly summary; {} when
    run.json can't be read (a dry run without root)."""
    try:
        entries = cluster.run_entries(again=True)
        dead, away = look(entries)
        return {e["what"]: f"running since {since(e)}" + ("" if e["node"] == pve.here() else f" on {e['node']}")
                for e in entries if job_key(e) not in dead | away}
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return {}


class JobLock:
    """This node's locks for one job, files in LIB: a build of <recipe> holds recipe-<recipe>.lock and a slot, one of
    build-1.lock to build-<MAX_BUILDS>.lock, and library.lock from when it publishes; any other job library.lock. Two
    are shared, for older releases, which take them exclusively, so that theirs and these never overlap here: run.lock,
    the gate, by every job (v0.14.0 and older take it for any job; purge tests it), and build.lock by every build
    (v0.15.0 takes it for a build, whose clean-up destroys any other's instance). A `with` closes them all."""

    def __init__(self, recipe=None):
        self.recipe = recipe
        self.kind = "build" if recipe else "library"
        self.slot = 1   # a build's, once it has one
        self.frees = set()   # the kinds of job that may have waited for this one
        self.since = None    # its place in line (time.time()): when it came, or took the lock without waiting
        self.beside = None   # the job_keys of the builds that left this one no room, if its unit is to try again
        self.files = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for f in self.files.values():
            f.close()

    def flock(self, name, how):
        """True once this job has <name>.lock (LOCK_SH, LOCK_EX), False if another holds it."""
        if name not in self.files:
            self.files[name] = open(os.path.join(config.LIB, name + ".lock"), "w")
        try:
            fcntl.flock(self.files[name], how | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def take(self):
        """The gate and this job's own locks, all or none, without waiting."""
        if not self.flock("run", fcntl.LOCK_SH):
            return False
        if not (self.take_slot() if self.recipe else self.flock("library", fcntl.LOCK_EX)):
            self.free()
            return False
        self.frees = {self.kind}
        return True

    def take_slot(self):
        """True with the recipe's lock and a build slot, the lowest that's free, and no build of v0.15.0's here."""
        if not self.flock("build", fcntl.LOCK_SH) or not self.flock(f"recipe-{self.recipe}", fcntl.LOCK_EX):
            return False
        for n in range(1, MAX_BUILDS + 1):
            if self.flock(f"build-{n}", fcntl.LOCK_EX):
                self.slot = n
                return True
        return False

    def free(self, *names):
        """<names>' locks given up; all of them with none named."""
        for name in names or tuple(self.files):
            if name in self.files:
                fcntl.flock(self.files[name], fcntl.LOCK_UN)


LOCK_POLL = 5   # seconds between a waiting job's tries


def repeatable(state_path=None):
    """Whether this job's unit would do the same: the site config's tree and the cluster's own state, not another
    --root or --state."""
    return config.TREE == os.path.abspath(config.CFG["tree"]) and state_path in (None, config.STATE)


def take_lock(lock, job, label, restart=True, windows=()):
    """<lock> (a JobLock) and an entry in run.json for <job> ("build hello", "refresh"). Returns None once it holds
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
                waiting.queue_join(key, windows, restart, lock.recipe)
                joined = True
            except OSError as e:
                if not unplaced:   # once, not at each try
                    print(f"{config.LOG_PREFIX}: {label} waits without a place in line ({e})", file=sys.stderr)
                unplaced = True

    def try_lock():
        """True with the lock held and nobody before this job in line."""
        if waiting.queue_ahead(key, lock.recipe) or lock.kind == "library" and publishing(waiting.queue_joined(key)):
            return False
        if not lock.take():
            return False
        if waiting.queue_ahead(key, lock.recipe):   # it came while this one took the lock
            lock.free()
            return False
        return True

    def wait():
        """None with the lock held, else why not."""
        nonlocal waited
        while not try_lock():
            waited = True
            join()
            if time.monotonic() > end:
                ahead = waiting.queue_ahead(key, lock.recipe)
                if ahead and not waiting.queue_full(lock.kind, lock.recipe):
                    return f"not its turn after {pipeline.LOCK_WAIT} s: {ahead} goes first"
                return f"still locked after {pipeline.LOCK_WAIT} s, by {lock_holder(lock.kind, recipe=lock.recipe)}"
            time.sleep(LOCK_POLL)
        return None

    def claim():
        """None with run.json written and the place in line given up, else why not. The lock is held."""
        if joined:
            waiting.queue_mine(key)
        else:   # straight to the lock: another process may be waiting to run the same job
            waiting.queue_free(key)
        why = is_runner() if waited else None
        if why:
            return why
        try:
            other = mark_job(job, lock.recipe, lock.slot)
        except OSError as e:   # no quorum: nothing in the cluster could record the job either
            return f"{config.CLUSTER_LIB}/run.json not written ({e})"
        if other:
            join()
            return f"an image job runs on {other}"
        try:
            lock.since = waiting.queue_joined(key) or time.time()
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
        why = f"systemd stopped it while it waited for its lock (held by {lock_holder(lock.kind, recipe=lock.recipe)})"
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


def goes_first(waits, joined):
    """Whether a build that waits to publish since <waits> goes before a refresh in line since <joined> (time.time(),
    None: not in line). It does, as it would lose its tested image if it waited too long; but with several builds one
    may always be waiting, so a refresh lets go only those that came in its first LOCK_WAIT in line."""
    return MAX_BUILDS == 1 or joined is None or waits < joined + pipeline.LOCK_WAIT


def publishing(joined=None):
    """Whether a build on this node waits to publish its tested image and goes before a refresh in line since <joined>
    (goes_first)."""
    try:
        entries = cluster.run_entries(again=True)
    except (OSError, ValueError):   # no job gets past mark_job then
        return False
    return any(e["node"] == pve.here() and e.get("phase") == "publish" and not e.get("library")
               and goes_first(e.get("waits", 0), joined) and verdict(e, None) == "live" for e in entries)


def before_me(entries, gone, waits):
    """Whether this build, waiting to publish since <waits>, lets another job here go first: a build that has waited
    longer, or a refresh that has let builds go first for long enough (goes_first). <gone>: job_keys to leave out."""
    if any(e["node"] == pve.here() and e.get("phase") == "publish" and not e.get("library")
           and job_key(e) not in gone and job_key(e) != my_key() and e.get("waits", 0) < waits for e in entries):
        return True
    joined = waiting.queue_next_refresh()
    return joined is not None and not goes_first(waits, joined)


def take_library(lock, started, beside=0):
    """The library for a build that has its tested image ready, on top of the JobLock <lock> it holds. Waits for a
    refresh, distribute, restore-image or another build's publishing to end, on any node, until JOB_MAX after <started>
    (time.monotonic(): when the build began) and the <beside> seconds it waited for room, and at least LOCK_WAIT; then
    raises a BuildFailed that isn't recorded, so the next run builds again. Builds here go in the order they came.
    Raises Superseded when another node has taken this build for dead. Nothing is published before this returns.

    run.json is read at each try; whether the jobs in it still run is asked (look: pvesh, and SSH to their nodes) when
    they change, every ASK_AGAIN, and before the library is taken."""
    end = max(started + beside + JOB_MAX, time.monotonic() + pipeline.LOCK_WAIT)
    waits = time.time()
    lock.frees.add("library")
    have = marked = told = False   # marked: its entry says it waits to publish, so no refresh here goes first
    gone, seen, asked = set(), None, 0

    def holder(entries):
        """The first of <entries> that keeps the library from this build, or None: none here, once <have>."""
        return conflict([e for e in entries if job_key(e) not in gone and job_key(e) != my_key()
                         and not (have and e["node"] == pve.here())], None, True)

    def claim(mine, others):
        """The node of the job that holds the library, None once this one does."""
        other = holder(others)
        mine.update(phase="publish", waits=waits, library=have and not other)
        return None if mine["library"] else other["node"] if other else pve.here()
    while True:
        last, turn = time.monotonic() > end, True   # last: whoever's turn it is, rather than lose the image
        have = False
        try:
            turn = last or MAX_BUILDS == 1 or not before_me(cluster.run_entries(again=True), gone, waits)
            have = turn and lock.flock("library", fcntl.LOCK_EX)
            entries = cluster.run_entries(again=True)
            now = [(job_key(e), e.get("library")) for e in entries if job_key(e) != my_key()]
            if now != seen or time.monotonic() - asked > ASK_AGAIN or (have and not holder(entries)):
                dead, away = look(entries)
                gone, seen, asked = dead | away, now, time.monotonic()
            other = holder(entries)
            if marked and (other or not have):   # nothing new to say in run.json
                busy = other["node"] if other else pve.here()
            else:
                busy = change_mine(claim)
                marked = True
        except ValueError:
            busy = UNREADABLE
        except OSError as e:   # no quorum, or the lock's file can't be opened: it may pass
            busy = f"an unknown node ({e})"
        if busy is None:
            return
        if have:   # held here, but not in the cluster: another job here must not wait for it
            lock.free("library")
        if time.monotonic() > end and turn:
            e = instance.BuildFailed("publish", "library lock", f"another image job on {busy} still held the image "
                                     f"library ({lock_holder('library', anywhere=True)}); the tested image wasn't "
                                     "published")
            e.record = False
            raise e
        if not told:
            print(f"{config.LOG_PREFIX}: the image is tested; waiting to publish it: an image job runs on {busy}",
                  flush=True)
            told = True
        time.sleep(LOCK_POLL)


def finish_job(lock, done=None):
    """The end of a job that held <lock> (a JobLock): its entry in run.json gone, the lock freed, and the jobs that
    gave up waiting for it started again: builds after a build (they take the free slots in their order), a refresh
    after a job that held the library. <done>: this job's own key, whose entry (the same job, asked for again while it
    ran, and given up) goes: it has just run, and its unit, still active, couldn't be started. The line is looked at
    before the lock is freed, so none behind goes first, and after, for a job that gave up in between (take_lock's last
    try finds the lock free, or this finds the job). A stop in here (clear_job may wait for the cluster's mutex) still
    frees the lock and starts the line.

    A build that found no room beside others (<lock>.beside) goes back in line instead, for one of them to start when
    it ends. It has freed no room, so it starts no build that waits for some, itself included; unless one of those
    others ended since it looked, too early to see it in line: then nobody else would. SIGTERM is ignored from here, as
    in take_lock: its unit may be restarted while this process still exits."""
    def freed():
        """Whether this job may have made room, or a build that was in its way has."""
        if lock.beside is None:
            return True
        try:
            return bool(lock.beside - {job_key(e) for e in room.others(once=True)[0]})
        except instance.BuildFailed:   # can't tell: the daily run starts it
            return False
    try:
        if lock.beside is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            done, key = None, done
        try:
            if lock.beside is not None:
                waiting.queue_room(key, lock.recipe, lock.since)
            elif done:
                waiting.queue_done(done)
        except OSError as e:
            print(f"{config.LOG_PREFIX}: {waiting.queue_path()} not written ({e})", file=sys.stderr)
        clear_job()
        start_waiting(done=done, kinds=lock.frees, room=freed())
    finally:
        lock.free()
        start_waiting(done=done, kinds=lock.frees, room=freed())


def start_waiting(only=None, done=None, kinds=None, room=True):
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
    return waiting.queue_start(only, done, kinds, room)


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
