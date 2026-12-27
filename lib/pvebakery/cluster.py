"""pvebakery.cluster: the cluster's shared state files changed by one process at a time (mutex()), and run.json, the
record of the jobs running on any node.

Builds, refreshes and the daily run change the same few files in CLUSTER_LIB, and may run at the same time, on more than
one node when the runner has just moved. Each change reads the file again inside the mutex and writes back only what it
changed (update_json), so none is lost.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import contextlib
import copy
import errno
import json
import os
import re
import time

from pvebakery import common, config

# Proxmox's own cluster locks (PVE::Cluster's cfs_lock), used the way it uses them: a directory here is made on every
# node in one order, so only one mkdir of a name wins, and none works without quorum. pmxcfs removes one unchanged for
# 120 s when another process asks for it (utime 0), so a holder that was killed doesn't keep it.
LOCK_DIR = config.env("PVE_LOCKS", "/etc/pve/priv/lock")
MUTEX = "pvebakery-state"
MUTEX_WAIT = 150   # seconds to wait for it: longer than that expiry
MUTEX_LIMIT = 60   # seconds a holder may write, or remove the directory, after it made it: half the expiry
MUTEX_POLL = 0.2
READ_AGAIN = 0.2   # seconds before a run.json that didn't parse is read once more


class Section:
    """The time inside one mutex()."""

    def __init__(self, started):
        self.started = started

    def fresh(self, need=0):
        """Whether the mutex is this process's for <need> more seconds, whatever the other nodes' clocks say."""
        return time.monotonic() - self.started + need < MUTEX_LIMIT

    def check(self, need=0):
        """Raises OSError unless fresh(<need>): called right before each write, so a process that stalled in here never
        writes over what the next holder wrote."""
        if not self.fresh(need):
            raise OSError(errno.ETIMEDOUT, "the cluster's state lock was held too long; nothing written",
                          os.path.join(LOCK_DIR, MUTEX))


@contextlib.contextmanager
def mutex(wait=None):
    """The cluster's shared files are this process's to change, for under MUTEX_LIMIT seconds; yields the Section, whose
    check() goes before each write. Raises OSError if it can't be had: no quorum, or held for <wait> seconds
    (MUTEX_WAIT). Never taken twice by one process, and nothing slow goes inside (an SSH call only with a time limit
    that check(need) has allowed for).

    At the end the directory is removed only while it's surely still this process's: after MUTEX_LIMIT it's left to
    expire, since it may have already, and be another node's by now. A stop between the mkdir and the first line here
    leaves it to expire too."""
    path = os.path.join(LOCK_DIR, MUTEX)
    with contextlib.suppress(FileExistsError):   # there on every node; made if not, as Proxmox does
        os.mkdir(LOCK_DIR, 0o700)
    end = time.monotonic() + (MUTEX_WAIT if wait is None else wait)
    section = None
    try:
        while section is None:
            asked = time.monotonic()   # from before the mkdir: it may take long to answer
            try:
                os.mkdir(path)
                section = Section(asked)
            except OSError as e:   # EBUSY: pmxcfs is catching up; anything else (EACCES: no quorum) won't pass
                if e.errno not in (errno.EEXIST, errno.EBUSY):
                    raise
                if time.monotonic() > end:
                    raise OSError(errno.ETIMEDOUT, "the cluster's state lock stayed held", path) from None
                with contextlib.suppress(OSError):   # asks pmxcfs to remove one that has expired; always an error
                    os.utime(path, (0, 0))
                time.sleep(MUTEX_POLL)
        yield section
    finally:
        if section is not None and section.fresh():
            with contextlib.suppress(OSError):   # it expires
                os.rmdir(path)


_ABSENT = object()


def merge_changes(fresh, before, after):
    """<fresh> with what changed between <before> and <after> (keys set, changed or gone), in dicts of dicts at any
    depth; every other key as <fresh> has it. None of the three is changed."""
    out = dict(fresh)
    for k in {**before, **after}:
        was, now = before.get(k, _ABSENT), after.get(k, _ABSENT)
        if now is _ABSENT:
            out.pop(k, None)
        elif was is not _ABSENT and was == now:
            continue
        elif isinstance(now, dict) and isinstance(out.get(k), dict):
            out[k] = merge_changes(out[k], was if isinstance(was, dict) else {}, now)
        else:
            out[k] = copy.deepcopy(now)
    return out


def update_json(path, before, after):
    """The JSON file <path> with this process's changes, <before> as it read it to <after>, on top of whatever another
    wrote meanwhile. A file that doesn't parse is written afresh. Raises OSError when it can't be written."""
    with mutex() as section:
        try:
            fresh = common.load_json(path)
        except ValueError:
            fresh = {}
        merged = merge_changes(fresh, before, after)
        section.check()
        common.write_json(path, merged)


# ---- run.json ----------------------------------------------------------------------------------------------------
# {"node", "pid", "what", "started", "jobs": [entry, …]}. `jobs` has every job running on any node; an entry: node,
# proc (waiting.queue_proc: boot id, pid, start time), pid, what ("build hello", "refresh"), started, recipe (a build's,
# else null), library (true while the job holds the library), phase ("publish" once a build waits to), waits (since
# when it does), parent (the parent file a build uses, never pruned), owned (true: it marks what it makes, owner.py;
# v0.15.0's have neither this nor the next ones), slot (a build's, jobs.JobLock), and what a build keeps for itself
# (room.py): on (its build node), space, memory, vmids, checked. The keys beside `jobs` are for v0.14.0 and older, which
# know one job: any running one, `started` the last write, and no `node` when jobs run on two (they take that as a job
# they can't read, and wait). A file with no `jobs` is one of theirs: a single entry with no proc.

def run_path():
    return os.path.join(config.CLUSTER_LIB, "run.json")


def run_entries(again=False):
    """run.json's entries, [] when no job runs. Raises ValueError when it can't be understood (its callers count that
    as a job running) and OSError when it can't be read. <again>: outside the mutex, where a write may be halfway
    through, one that doesn't parse is read once more."""
    try:
        with open(run_path(), encoding="utf-8") as f:
            doc = json.load(f)
        entries = doc["jobs"] if "jobs" in doc else [{k: doc.get(k) for k in ("node", "pid", "what", "started")}]
        for e in entries:
            if not isinstance(e["node"], str):
                raise TypeError("no node")
            e["started"] = float(e["started"])
            if e.get("proc") is not None and not re.fullmatch(r"\S+ \d+ \d+", e["proc"]):
                raise ValueError("no process")
        return entries
    except FileNotFoundError:
        return []
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        if again:
            time.sleep(READ_AGAIN)
            return run_entries()
        raise ValueError(f"{run_path()} unreadable ({type(e).__name__}: {e})") from None


def change_run(change):
    """run.json changed under the mutex: <change> gets its entries, a list to alter in place; returns what it returns.
    Written only if they changed, and removed with the last one. Raises as run_entries and mutex do."""
    with mutex() as section:
        entries = run_entries()
        before = copy.deepcopy(entries)
        got = change(entries)
        if entries != before:
            section.check()
            if entries:
                head = {k: entries[0].get(k) for k in ("node", "pid", "what")}
                if len({e["node"] for e in entries}) > 1:
                    del head["node"]
                common.write_json(run_path(), {**head, "started": time.time(), "jobs": entries})
            else:
                os.remove(run_path())
        return got
