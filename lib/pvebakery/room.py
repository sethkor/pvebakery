"""pvebakery.room: what a build needs beside the others that run: disk space and memory on its nodes, a VMID, and its
parent's download. Each is kept for it in its entry of run.json (cluster.py), checked and written in one step under the
cluster's mutex, so two builds never count on the same room.

An entry's keys: `space` {node: GiB} and `memory` {node: MiB} the build may use, `vmids` [the one it uses now], `on` the
node it builds on, `checked` true once its parent's digest was right. A running build's use is counted twice, in what
its node says is used and in what it keeps: that errs towards fewer builds at a time.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import subprocess
import sys
import time

from pvebakery import cluster, config, distribution, instance, jobs, pve, recycle

ROOM_WAIT = 1800   # seconds a build waits for room beside others; it holds nothing then, so no two wait for each other
ROOM_POLL = 30
UNSEEN = "memory not looked at"   # claim_room's <mib> when no other build kept any, its answer when one does now
RIDE_OUT = 300   # seconds run.json may stay unreadable or unwritable (no quorum) before that ends a build under way
# What a figure or list from Proxmox that can't be read raises
NO_ANSWER = (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError)


def ride_out(step):
    """<step>(), which reads or changes run.json, tried for RIDE_OUT: the mutex, or quorum, comes back, and a build may
    be hours in. Then a BuildFailed that isn't recorded."""
    end = time.monotonic() + RIDE_OUT
    while True:
        try:
            return step()
        except (OSError, ValueError) as e:
            if time.monotonic() >= end:
                raise not_noted(e) from None
            print(f"{config.LOG_PREFIX}: {cluster.run_path()}: {type(e).__name__}: {e}; trying again", file=sys.stderr)
        time.sleep(jobs.LOCK_POLL)


def noted(change):
    """jobs.change_mine(<change>), as ride_out does it."""
    return ride_out(lambda: jobs.change_mine(change))


def not_noted(e):
    failure = instance.BuildFailed("setup", "run record", f"{cluster.run_path()} not written ({type(e).__name__}: {e})")
    failure.record = False
    return failure


def others(once=False):
    """(entries, over): run.json's other jobs that count, and the job_keys of those that don't: over, or their node
    offline. Read as ride_out does it, or <once>; then a BuildFailed that isn't recorded."""
    def read():
        return [e for e in cluster.run_entries(again=True) if jobs.job_key(e) != jobs.my_key()]
    try:
        entries = read() if once else ride_out(read)
    except (OSError, ValueError) as e:
        raise not_noted(e) from None
    dead, away = jobs.look(entries)
    return [e for e in entries if jobs.job_key(e) not in dead | away], dead | away


def builds_beside():
    """The job_keys of the other builds that keep room or a VMID, for NoRoom: one that only waits for it frees none."""
    return {jobs.job_key(e) for e in others()[0] if e.get("space") or e.get("vmids")}


def kept_on(entries, what, node):
    """How much `what` ("space", "memory") the jobs of <entries> keep on <node>."""
    return sum((e.get(what) or {}).get(node, 0) for e in entries)


def reserved_gib(node):
    """The GiB running builds keep on <node>, but this process's: a copy leaves them. Fails open: 0 when run.json can't
    be read, so the copy then checks for its own room and the margin alone, and may take what a build counts on."""
    try:
        return kept_on(others(once=True)[0], "space", node)
    except instance.BuildFailed:
        return 0


def crowded(node, need, memory):
    """Why a build that needs <need> GiB and <memory> MiB wouldn't fit on <node> now, beside what running builds keep
    there; None when it would. For the choice of a node: take_room says for good."""
    now = others()[0]
    kept, free = kept_on(now, "space", node), pve.free_gib(node)
    if free < need + kept:
        return (f"only {free:.1f} GiB free in {config.STORAGE}{f', {kept} of it kept for other builds' if kept else ''}"
                f", needs {need}")
    kept = kept_on(now, "memory", node)
    mib = memory_free(node) if kept else None
    if kept and (mib is None or mib < memory + kept):
        return (f"{'unknown' if mib is None else mib} MiB of memory available, {kept} of it kept for other builds, "
                f"needs {memory}")
    return None


def claim_room(mine, now, node, space, memory, free, mib):
    """take_room's <space> and <memory> in entry <mine>, given <free> ({node: GiB}) and <mib> of memory (None: it
    couldn't be read), beside the jobs <now>: None once they are, else why not. UNSEEN, for a <mib> that is: a build
    that keeps memory there came after this one looked, so memory has to be looked at first."""
    for n, gib in space.items():
        kept, need = kept_on(now, "space", n), config.MIN_FREE_GIB + gib
        if free[n] < need + kept:
            return (f"{free[n]:.1f} GiB free in {config.STORAGE} on {n}, {kept} of it kept for other builds; "
                    f"needs {need}")
    kept = kept_on(now, "memory", node)
    if kept and mib is UNSEEN:
        return UNSEEN
    if kept and (mib is None or mib < memory + kept):
        return (f"{'unknown' if mib is None else mib} MiB of memory available on {node}, {kept} of it kept for other "
                f"builds; needs {memory}")
    mine.update(on=node, space=dict(space), memory={node: memory})
    return None


def take_room(node, space, memory, log, pinned=()):
    """Keeps <space> ({node: GiB}, over config.MIN_FREE_GIB) and <memory> (MiB, on the build node <node>) for this
    build. Memory is looked at only when another build runs on <node>. Returns ({node: the free GiB its recycle bin was
    emptied to, 0 if it wasn't}, the seconds it waited). <pinned>: images that stay in the bin (recycle.make_room).

    Raises BuildFailed ("free space", backed off) when a node hasn't the room and no other build keeps any there. When
    one does, waits for it to end, up to ROOM_WAIT, then raises NoRoom. Free space that can't be read is no answer
    that round, and it looks again; with no other build to wait for at the start, a BuildFailed that isn't backed off."""
    began, told, look = time.monotonic(), False, False
    while True:
        beside, over = others()
        freed, free, unread = {}, {}, None
        for n, gib in space.items():
            kept, need = kept_on(beside, "space", n), config.MIN_FREE_GIB + gib
            try:
                # This node: the recycle bin emptied, oldest first, before failing for room (its estimate: ZFS frees
                # late). Beside a build that keeps room, only if that makes enough: else this one waits, and the bin
                # stays.
                if not kept or (n == pve.here() and pve.free_gib(n) + recycle.size_gib(pinned) >= need + kept):
                    freed[n] = recycle.make_room(n, need + kept, log.line, pinned)
                free[n] = max(freed.get(n, 0), pve.free_gib(n))
            except NO_ANSWER as e:
                unread = f"the free space in {config.STORAGE} on {n} can't be read ({type(e).__name__})"
                break
            if free[n] < need and not kept:
                raise instance.BuildFailed("setup", "free space", f"only {free[n]:.1f} GiB free in {config.STORAGE} on "
                                           f"{n}; needs {need} for this build")
        if unread:
            if not told and not any(e.get("space") for e in beside):
                raise instance.BuildFailed("setup", "storage", unread)
            why = unread
        else:
            mib = memory_free(node) if look or kept_on(beside, "memory", node) else UNSEEN
            why = noted(lambda mine, now, free=free, over=over, mib=mib: claim_room(
                mine, [e for e in now if jobs.job_key(e) not in over], node, space, memory, free, mib))
        if why is UNSEEN:   # two builds that began together: at once, not after ROOM_POLL, and only once
            look = True
            continue
        waited = time.monotonic() - began
        if why is None:
            if told:
                log.line(f"room: there is now, after {round(waited)} s")
            return freed, waited
        if waited > ROOM_WAIT:
            raise instance.NoRoom("setup", "room", f"no room beside {jobs.lock_holder('build', anywhere=True)} after "
                                  f"{ROOM_WAIT // 60} minutes: {why}",
                                  [jobs.job_key(e) for e in beside if e.get("space")])
        if not told:
            log.line(f"room: waiting for {jobs.lock_holder('build', anywhere=True)}: {why}")
            told = True
        time.sleep(ROOM_POLL)


def memory_free(node):
    """pve.free_mib(<node>), None when it can't be read: then this build waits, or runs alone, as without a figure."""
    try:
        return pve.free_mib(node)
    except NO_ANSWER:
        return None


def release_room(*keys):
    """What this build keeps goes from its entry, for others to have: <keys>, or all of it when the build is over but
    not its run. Best effort: its entry goes with the run."""
    def drop(mine, _):
        for k in keys or ("space", "memory", "vmids", "parent", "checked"):
            mine.pop(k, None)
    try:
        jobs.change_mine(drop)
    except (OSError, ValueError, instance.Superseded) as e:
        print(f"{config.LOG_PREFIX}: {', '.join(keys) or 'the room'} this build kept isn't given up before its run "
              f"ends: {e}", file=sys.stderr)


def reserve_vmid(infra):
    """A VMID of <infra>'s range for this build's next instance: no guest has it, and no other build of pvebakery's has
    or takes it. One reservation at a time: the instance made with the last one is gone, or keeps its VMID by being
    there. Raises BuildFailed when the range is full, NoRoom when it's other builds that fill it."""
    while True:
        dead = over_jobs()
        taken = vmids_kept(dead)
        try:
            vmid = instance.free_vmid(infra, taken)
        except instance.BuildFailed as e:
            if not any(infra["vmidRange"][0] <= v <= infra["vmidRange"][1] for v in taken):
                raise
            raise instance.NoRoom(e.stage, e.step, f"{e.detail} beside "
                                  f"{jobs.lock_holder('build', anywhere=True)}", builds_beside()) from None

        if claim_vmid(vmid, dead):   # else taken since it was looked up
            return vmid


def over_jobs():
    """The job_keys of run.json's jobs that are over. One whose node is offline isn't: it may run on, cut off."""
    return ride_out(lambda: jobs.look(cluster.run_entries(again=True))[0])


def vmids_in(entries, dead):
    return {v for e in entries if jobs.job_key(e) not in dead for v in e.get("vmids") or ()}


def vmids_kept(dead):
    """The VMIDs run.json's other jobs keep, but those <dead>."""
    return ride_out(lambda: vmids_in([e for e in cluster.run_entries(again=True)
                                      if jobs.job_key(e) != jobs.my_key()], dead))


def claim_vmid(vmid, dead=None):
    """<vmid> kept for this build: for its next instance, or a leftover's while it destroys that. False when another
    build has it, but those <dead> (over_jobs, asked here if None)."""
    dead = over_jobs() if dead is None else dead

    def claim(mine, now):
        if vmid in vmids_in(now, dead):
            return False
        mine["vmids"] = [vmid]
        return True
    return noted(claim)


def wait_parent(file, before, node, content, log):
    """Waits while a build of <before> (job_keys: those that named parent <file> on <node> before this one) downloads
    it, up to config.DOWNLOAD_TIMEOUT: that one ended, checked it, or the file is there (<content>, as
    pve.cached_files). A list that can't be read is no answer that round; still none at the end, a NoRoom."""
    end, told, unread = time.monotonic() + config.DOWNLOAD_TIMEOUT, False, None
    while before and time.monotonic() < end:
        try:
            there, unread = file in pve.cached_files(node, content), None
        except NO_ANSWER as e:
            there, unread = False, e
        if there:
            return
        if not unread and not any(jobs.job_key(e) in before and e.get("parent") == file and not e.get("checked")
                                  for e in others()[0]):
            return
        if not told:
            log.line(f"parent: waiting for another build's download of {file} to {node}")
            told = True
        time.sleep(jobs.LOCK_POLL)
    if unread:
        raise instance.NoRoom("setup", "parent", f"{config.STORAGE} on {node} couldn't be read ({type(unread).__name__}) "
                              f"to see whether another build's download of {file} is there", before)


def parent_checked():
    """This build's parent has the right digest: no other build deletes it from here on (drop_bad_parent)."""
    noted(lambda mine, _: mine.update(checked=True))


def drop_bad_parent(file, node, remove):
    """<remove>(timeout) deletes parent <file> from <node>, unless another build found it good and may be using it
    (False then). One that has yet to check it finds the wrong file too, or none. Raises as <remove> and mutex do."""
    dead, _ = jobs.look(cluster.run_entries(again=True))
    with cluster.mutex() as section:
        if any(e.get("parent") == file and e.get("on") == node and e.get("checked") for e in cluster.run_entries()
               if jobs.job_key(e) not in dead and jobs.job_key(e) != jobs.my_key()):
            return False
        section.check(distribution.PARENT_RM)
        remove(distribution.PARENT_RM)
    return True
