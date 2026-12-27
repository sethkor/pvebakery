"""pvebakery.waiting: the line of jobs waiting for a lock (CLUSTER_LIB/waiting.json), served in the order they
arrived, and started again when the lock frees if they gave up. Builds wait for a build slot and their recipe, and
refreshes for the library (jobs.JobLock), so each waits only behind its own kind (queue_kind).

A build or a refresh that finds its lock taken puts itself in the line (queue_join) before it waits, so one that gives
up, or whose process or node dies, is still there. The job that releases the lock starts each such entry's unit again
(queue_start, from jobs.finish_job); it waits as any other does, in its old place. The runner's daily run does the
same, for entries nothing released the lock for (a node restarted, or another node became the runner).

An entry: {since, node, proc (queue_proc: the process waiting, None once it gave up), windows, restart, starting,
recipe (a build's, else null; not in one of v0.15.0's or older), room (true: a build that had a slot but found no room beside
the others, queue_room)}. Its key is the job ("build hello", "refresh"). A job no unit can repeat (a refresh by name,
another --root or --state) has its pid in the key and restart false: it holds a place only while it waits.

The file is changed under this node's waiting.lock and the cluster's mutex (cluster.py), so no node's write loses
another's.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import contextlib
import datetime
import fcntl
import os
import re
import subprocess
import sys
import time

from pvebakery import cluster, common, config, jobs, pve, schedule, times

START_GRACE = 120   # seconds a unit started again has to take its place before jobs behind it stop waiting for it


class Displaced(Exception):
    """This job's entry is gone or another process's: that one runs the job (or already has), so this one mustn't."""


def queue_kind(key):
    """Which lock job <key> waits for: "build" or "library"."""
    return "build" if key.startswith("build ") else "library"


def queue_path():
    return os.path.join(config.CLUSTER_LIB, "waiting.json")


def queue_proc(pid):
    """What tells process <pid> of this boot from any other: the boot's id and the process's start time; None when it
    isn't running."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            boot = f.read().strip()
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            start = f.read().rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return None
    return f"{boot} {pid} {start}"


def proc_here(proc):
    """Whether process <proc> (queue_proc's) still runs on this node: "live", "dead" or "unknown". Dead only when /proc
    says so, by answering without it: any other error says nothing."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            text = f.read()
    except (OSError, ValueError):
        return "unknown"
    try:
        with open(f"/proc/{proc.split()[1]}/stat", encoding="utf-8", errors="replace") as f:
            text += f.read()
    except (FileNotFoundError, ProcessLookupError):   # none with that pid, or it ended just now
        pass
    except OSError:
        return "unknown"
    return proc_verdict(proc, text)


def proc_verdict(proc, text):
    """Whether process <proc> (queue_proc's) still runs on the node that answered `cat boot_id /proc/<pid>/stat` with
    <text>: "live", "dead" (another boot, no such process, or another one with its pid) or "unknown" (no answer)."""
    boot, _, stat = text.partition("\n")
    if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot):
        return "unknown"
    want_boot, _, want_start = proc.split()
    if boot != want_boot or not stat.strip():
        return "dead"
    fields = stat.rpartition(")")[2].split()
    if len(fields) < 20:
        return "unknown"
    return "live" if fields[19] == want_start else "dead"


def queue_live(e):
    """True while the process that made entry <e> waits on this node."""
    try:
        pid = int(e["proc"].split()[1])
    except (KeyError, AttributeError, IndexError, ValueError):
        return False
    return e.get("node") == pve.here() and queue_proc(pid) == e["proc"]


def queue_valid(e):
    """Whether <e> has an entry's shape: anything else in the file (an edit by hand, another release's) is ignored."""
    if not (isinstance(e, dict) and isinstance(e.get("since"), (int, float))
            and isinstance(e.get("starting") or 0, (int, float)) and isinstance(e.get("windows") or [], list)):
        return False
    try:
        for w in e.get("windows") or []:
            schedule.in_window(w, times.utc_now())
        times.stamp(datetime.datetime.fromtimestamp(e["since"], times.UTC))   # queue_since shows it
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return False
    return True


def queue_read():
    """{job: entry}, the well-formed ones. A file that isn't JSON is an empty line, said on stderr: it's written
    afresh by the next job that waits, and must never keep one from running. Raises OSError if it can't be read."""
    try:
        got = common.load_json(queue_path())
    except ValueError as e:
        print(f"{config.LOG_PREFIX}: {queue_path()} unreadable ({type(e).__name__}): taken as empty", file=sys.stderr)
        return {}
    return {k: e for k, e in got.items() if queue_valid(e)}


@contextlib.contextmanager
def queue_change():
    """The line, to change: written back at the end if it did change. Raises OSError without quorum."""
    with open(os.path.join(config.LIB, "waiting.lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with cluster.mutex() as section:
            line = queue_read()
            before = {k: dict(e) for k, e in line.items()}
            yield line
            if line != before:
                section.check()
                common.write_json(queue_path(), line)


def queue_order(line):
    """The jobs of <line>, first to run first: by arrival, but a refresh with a guest whose refreshWindow is open now
    goes first (among the refreshes: builds don't wait for the same lock)."""
    now = times.utc_now()

    def rank(key):
        e = line[key]
        return not any(schedule.in_window(w, now) for w in e.get("windows") or ()), e["since"], key
    return sorted(line, key=rank)


def queue_coming(e):
    """Whether entry <e> is waiting on this node now, or was started again less than START_GRACE ago."""
    return queue_live(e) or 0 <= time.time() - (e.get("starting") or 0) < START_GRACE


def queue_turn(ahead, recipe, running, max_builds):
    """The job a build of <recipe> lets go first, or None when it may take a slot. <ahead>: (job, recipe or None) of the
    builds before it in line, in order; <running>: the recipes building here. One whose recipe is building, or before it
    in line already, waits for that build and not for a slot, so it holds nobody up. Whether a slot is really free is
    for the locks to say (jobs.JobLock): a build that's over may be in <running> a moment longer."""
    busy, first = set(running) if max_builds > 1 else set(), []
    for job, r in ahead:
        if r is None or r not in busy:
            first.append(job)
            if r is not None and r == recipe:
                return job
            busy.add(r)
    return first[0] if len(first) >= max(1, max_builds - len(set(running))) else None


def queue_ahead(key, recipe=None):
    """The job this one (a build's <recipe>) lets go first, or None: of those of its kind that wait before <key> in line
    (all of them if <key> has no entry), the first; a build only if they leave it no slot (queue_turn)."""
    line, ahead = queue_read(), []
    for k in queue_order(line):
        if k == key:
            break
        if queue_kind(k) == queue_kind(key) and queue_coming(line[k]):
            ahead.append((k, line[k].get("recipe")))
    if queue_kind(key) == "library" or not ahead:
        return ahead[0][0] if ahead else None
    return queue_turn(ahead, recipe, {e.get("recipe") for e in queue_holders("build")}, jobs.MAX_BUILDS)


def queue_joined(key):
    """When <key> came to the line (time.time()), or None if it isn't in it."""
    return (queue_read().get(key) or {}).get("since")


def queue_next_refresh():
    """When the refresh that's first in line, and coming, joined it (time.time()); None with none."""
    line = queue_read()
    return next((line[k]["since"] for k in queue_order(line)
                 if queue_kind(k) == "library" and queue_coming(line[k])), None)


def queue_join(key, windows=(), restart=True, recipe=None):
    """This process waits as <key>: a new entry, or the one it left when it gave up, whose place it keeps. Raises
    Displaced if another process on this node waits as <key> already."""
    me = os.getpid()
    with queue_change() as line:
        old = line.get(key) or {}
        if queue_live(old) and old["proc"] != queue_proc(me):
            raise Displaced(f"process {old['proc'].split()[1]} already waits for the lock to run it")
        line[key] = {"since": old.get("since", time.time()), "node": pve.here(), "proc": queue_proc(me),
                     "windows": list(windows), "restart": restart, "recipe": recipe}


def queue_mine(key):
    """Raises Displaced unless <key>'s entry is this process's."""
    e = queue_read().get(key)
    if not e or e.get("node") != pve.here() or e.get("proc") != queue_proc(os.getpid()):
        raise Displaced("another run of it took its place in the line")


def queue_free(key):
    """Raises Displaced if another process on this node waits as <key>."""
    e = queue_read().get(key) or {}
    if queue_live(e) and e["proc"] != queue_proc(os.getpid()):
        raise Displaced(f"process {e['proc'].split()[1]} already waits for the lock to run it")


def queue_take_back(key):
    """The place this process gave up a moment ago is its own again. Raises Displaced if a job that finished meanwhile
    has started its unit again (queue_start), or it's gone."""
    with queue_change() as line:
        e = line.get(key)
        if not e or e.get("proc") or e.get("starting"):
            raise Displaced("it has just been started again")
        e.update(node=pve.here(), proc=queue_proc(os.getpid()))


def queue_give_up(key):
    """This process stops waiting: its entry stays, to be started again, or goes if no unit can repeat the job."""
    with queue_change() as line:
        e = line.get(key)
        if e and e.get("node") == pve.here() and e.get("proc") == queue_proc(os.getpid()):
            if e.get("restart"):
                e["proc"] = None
            else:
                del line[key]


def queue_room(key, recipe, since):
    """This build, run by its unit, found no room beside the others: it's in line again, its place as of <since>, and
    given up, so a build that ends starts it (queue_start). One asked for again meanwhile keeps its own entry."""
    with queue_change() as line:
        if not queue_live(line.get(key) or {}):
            line[key] = {"since": since, "node": pve.here(), "proc": None, "windows": [], "restart": True,
                         "recipe": recipe, "room": True}


def queue_done(key):
    """The entry of <key>, the job finishing now, goes if it was asked for again while it ran, and gave up: it has just
    run. Before its run.json entry does, which keeps others from starting its unit (queue_start)."""
    if key not in queue_read():
        return
    with queue_change() as line:
        if key in line and not queue_coming(line[key]):
            del line[key]
            print(f"{config.LOG_PREFIX}: {key} was asked for again while it ran, and gave up waiting: not run again")


def queue_drop(*keys):
    """The entries of <keys> go: started, done, or no longer wanted."""
    with queue_change() as line:
        for k in keys:
            line.pop(k, None)


def queue_unit(key):
    """The unit that runs job <key>."""
    kind, _, name = key.partition(" ")
    return f"{config.UNIT_PREFIX}@{name}.service" if kind == "build" else f"{config.UNIT_PREFIX}-refresh.service"


def queue_holders(kind=None):
    """run.json's entries of the jobs running on this node (their process gone counts as none), of <kind> if given:
    those that hold a lock a job of that kind waits for."""
    try:
        entries = [e for e in cluster.run_entries(again=True) if e["node"] == pve.here()]
        out = []
        for e in entries:
            if not e.get("proc"):   # v0.14.0's or older: it holds everything
                alive, mine = queue_proc(int(e["pid"])), True
            else:
                alive = queue_proc(e["proc"].split()[1]) == e["proc"]
                mine = kind is None or bool(e.get("recipe") if kind == "build" else e.get("library"))
            if alive and mine:
                out.append(e)
        return out
    except (OSError, ValueError, KeyError, TypeError):
        return []


def queue_running():
    """The names of the jobs running on this node."""
    return {e.get("what") for e in queue_holders()}


def queue_full(kind, recipe=None):
    """Whether running jobs keep one of <kind> from starting, rather than those before it in line: for a build, one of
    its <recipe>, one of v0.15.0's (jobs.conflict), or as many as may run."""
    held = queue_holders(kind)
    return bool(held) if kind == "library" else (
        len(held) >= jobs.MAX_BUILDS or any(e.get("recipe") in (None, recipe) or not e.get("owned") for e in held))


def queue_start(only=None, done=None, kinds=None, room=True):
    """Starts each entry nothing on this node waits as (it gave up, its process died, or it waited on another node),
    first in line first; <only>: of these jobs alone (the daily run); <kinds>: of these kinds alone (queue_kind), whose
    lock has just been freed: any other would only wait again; <room> False: the job that ends found no room itself and
    so has freed none, and those that wait for it (queue_room) are left. Each then waits in its place. Returns the jobs
    started. <done>: the job finishing now, whose entry (asked for again while it ran, and given up) goes: it has just
    run, and a restart would stop its own unit. One started before that never took its place (its unit refuses: the
    storage or the tree isn't right, say) is left to the daily run, or every job behind it would wait for it again.
    Never raises for a unit that doesn't start or a file it can't write: the entry stays for the next release of the
    lock or the daily run. `restart`, not `start`: the unit of a job that has only just given up is still active while
    its process exits (ignoring the restart's SIGTERM: jobs.take_lock), and a start would join it and do nothing."""
    started = []
    try:
        with queue_change() as line:
            running = queue_running()   # asked for again meanwhile, and a restart would cut it off (daily)
            for k in queue_order(line):
                e = line[k]
                if kinds is not None and queue_kind(k) not in kinds:
                    continue
                if k in running or queue_coming(e) or (e.get("room") and not room):
                    continue
                if k == done:
                    del line[k]
                    print(f"{config.LOG_PREFIX}: {k} was asked for again while it ran, and gave up waiting: not run "
                          "again")
                elif e.get("starting") and only is None:
                    continue
                elif not e.get("restart"):   # its process died, and no unit can repeat it
                    del line[k]
                elif only is None or k in only:
                    e.update(proc=None, starting=time.time())
                    started.append(k)
    except OSError as e:
        print(f"{config.LOG_PREFIX}: {queue_path()} not written ({e}); no waiting job started", file=sys.stderr)
        return []
    failed = []
    for k in started:
        try:
            pve.run([schedule.SYSTEMCTL, "restart", "--no-block", queue_unit(k)])
            print(f"{config.LOG_PREFIX}: {k} started again: it was waiting for the lock")
        except (OSError, subprocess.SubprocessError) as e:   # systemd shutting down refuses it, say
            print(f"{config.LOG_PREFIX}: {k} waits for the lock but wasn't started ({type(e).__name__}); the next job "
                  "to finish or the daily run starts it", file=sys.stderr)
            failed.append(k)
    if failed:   # nothing waits START_GRACE for one that isn't coming
        try:
            with queue_change() as line:
                for k in failed:
                    line.get(k, {}).pop("starting", None)
        except OSError:
            pass
    return [k for k in started if k not in failed]


def queue_since():
    """{job: "waiting for the lock since <time>"} for the dry run and the weekly summary, first in line first; {} when
    it can't be read (a dry run without root). Jobs whose process died and that no unit can repeat aren't waiting."""
    try:
        line = queue_read()
    except OSError:
        return {}
    return {k: f"waiting for the lock since "
               f"{times.stamp(datetime.datetime.fromtimestamp(line[k]['since'], times.UTC))}"
            for k in queue_order(line) if line[k].get("restart") or queue_live(line[k])}


def queue_shutdown():
    """Whether a stop came from the node going down (its jobs stay in line, and a build it cut short isn't recorded as
    failed: pipeline.shutdown_failure) rather than from an operator stopping the unit or its time limit (that job leaves
    the line, or is recorded). Can't tell: True, as a job lost is worse than one run again."""
    try:
        p = subprocess.run([schedule.SYSTEMCTL, "is-system-running"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return p.stdout.strip() not in ("starting", "running", "degraded")
