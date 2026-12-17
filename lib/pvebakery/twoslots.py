"""pvebakery.twoslots: a two-slots swap's handover: the key read back, the after-readback hook run, the
new slot's handoverCheck, and the re-apply after a run; and a data volume handed from the old slot to the new one.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import itertools
import os
import re
import shlex
import signal
import subprocess
import time

from pvebakery import common, config, guest, instance, launch, pipeline, pve, recovery, schedule, times


def clock_hms():
    """The time now, HH:MM:SSZ (UTC), for a handover's times in the ✅."""
    return times.stamp(times.utc_now(), "%H:%M:%S")


def apply_now(names, log):
    """A two-slots swap's key read back: the after-readback hook run now, and waited for, so whatever reads the key
    renders the new slot's before the old slot stops. In a unit of its own, as reapply()'s, retried every 30 s while
    the hook run that started this refresh holds its lock (exit 75), for APPLY_WAIT. Returns the hook's exit code
    (systemd-run --wait passes it on; 76: this node isn't the runner any more, and the new runner runs the hook once
    when it takes over), or None if it couldn't be started or waited for."""
    if not guest.AFTER_READBACK:   # hooks.after_readback null: nothing renders the key
        return 0
    t0 = time.monotonic()
    try:
        pve.run([schedule.SYSTEMD_RUN, "--wait", "--collect", "--quiet",
                 f"--unit={config.UNIT_PREFIX}-handover-{os.getpid()}",
             "/bin/sh", "-c", f"for i in $(seq {guest.APPLY_WAIT // 30}); do {shlex.join(guest.AFTER_READBACK)}; "
             'rc=$?; [ "$rc" -ne 75 ] && exit "$rc"; sleep 30; done; exit 75'], timeout=guest.APPLY_WAIT + guest.APPLY_RUN)
        rc = 0
    except subprocess.CalledProcessError as e:
        rc = e.returncode
    except (subprocess.TimeoutExpired, OSError) as e:
        log.line(f"the after-readback hook for {', '.join(names)} not waited for ({type(e).__name__})")
        rc = None
    log.line(f"the after-readback hook ran for {', '.join(names)} before the old slot stops: exit {rc}, "
             f"{round((time.monotonic() - t0) / 60, 1)} min")
    return rc


def handover(lt, g, name, image, active, log):
    """The new slot g (healthy, active, its keys read back) takes over from slot <active>: when a key changed, the
    after-readback hook runs now (apply_now) so its readers render it, then g's handoverCheck must pass
    (Guest.handover; typically a call that only succeeds with the new key) before the caller stops the old slot.
    Returns the time it passed. Otherwise the old slot was never touched: the keys go back (Guest.put_keys_back) and
    are re-applied at once (reapply), so the readers have the old slot's key again now, not after the rest of the run
    (a warm pool's rebuild can take hours); if that re-apply can't start they stay in
    log.read_back for refresh_all's. The new slot is retired for a look, and BuildFailed step `handover` (held,
    HOLD_STEPS) says the old slot is still the active one. A systemd stop puts the keys back and ends the run; the
    next run retires the new slot (the state still names the old one)."""
    changed = sorted(getattr(g, "replaced", None) or {})
    why = None
    try:
        rc = apply_now(changed, log) if changed else 0
        if rc in (0, 76, None):   # ran, run by the new runner, or maybe still running: wait for it
            ok = g.handover()
        else:   # the lock held throughout, or the hook failed: the key may still have arrived from another run
            code, _, _ = g.exec(lt["handoverCheck"]["command"], guest.HANDOVER_EXEC, "handover")
            ok = code == 0
        if not ok:
            why = (f"the after-readback hook's exit {rc}" if rc not in (0, 76, None) else
                   f"not passed {guest.HANDOVER_WAIT // 60} min after the after-readback hook (exit {rc})")
    except instance.BuildFailed as e:
        if e.stage == "stopped":
            try:
                g.put_keys_back()
            except OSError as e2:   # the stop still ends the run; the next run retires the new slot
                log.line(f"{name}: the old slot's key not put back ({type(e2).__name__})")
            raise
        ok, why = False, f"{e.step}: {e.detail}"
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as e:
        ok, why = False, type(e).__name__
    if ok:
        at = clock_hms()
        log.read_back[:] = [n for n in log.read_back if n not in changed]   # applied: no re-apply at the end for them
        log.line(f"{name}: {g.name}'s handover check passed at {at}; stopping VM {active}")
        return at
    try:
        back = g.put_keys_back()
    except OSError as e:
        back = None
        log.line(f"{name}: the old slot's key not put back ({type(e).__name__})")
    if back and reapply(log, back):   # started: not again at the end of the run
        log.read_back[:] = [n for n in log.read_back if n not in back]
    try:
        g.retire()
        left = f"VM {g.vmid} is stopped, kept for a look until the next refresh replaces it"
    except instance.BuildFailed as e:
        if e.stage == "stopped":
            raise
        left = f"VM {g.vmid} may still run (its retire failed: {type(e).__name__}); the next refresh retires it"
    except Exception as e:
        left = f"VM {g.vmid} may still run (its retire failed: {type(e).__name__}); the next refresh retires it"
    keys_now = (f"{', '.join(back)} put back to VM {active}'s key, which a re-apply gives its readers again" if back
                else "no key changed" if back is not None
                else f"its key NOT put back: VM {active}'s key has to go back and `{config.hint('redeploy')}`")
    raise instance.BuildFailed("refresh", "handover", f"VM {g.vmid} on {image} didn't pass its handoverCheck ({why}), so VM "
                      f"{active} was never stopped and stays the active slot; {keys_now}; {left}") from None


REAPPLY_SEQ = itertools.count(1)


def reapply(log, names=None):
    """A key that something reads through the after-readback hook changed and wasn't applied during the run: run the
    hook now, as hints.redeploy's command does, in a unit of its own so this run doesn't wait for it. <names>: the
    components it's for (log.read_back's, unless given). Returns whether the unit started. The hook run that started
    this refresh may still hold its lock (exit 75): retried every 30 s for 30 minutes. Exit 76, this node isn't the
    runner any more (the runner moved since this refresh began), needs nothing: the new runner runs the hook once
    when it takes over, this key included. A two-slots swap doesn't wait for this: handover() applies before the old
    slot stops, and this runs for what that didn't apply: a first slot's key (no slot ran before it, so nothing is
    cut off until it runs) or, at once, the old slot's key put back after a failed handover. Until it runs the
    readers keep the key they have, and the hook's next run catches up."""
    what = ', '.join(sorted(set(log.read_back if names is None else names)))
    if not guest.AFTER_READBACK:   # hooks.after_readback null: nothing to re-apply
        return True
    try:
        # A unit name per call: handover() and the run's end can each start one, and the first may still be looping
        # on the hook's lock when the second starts (systemd-run refuses a name in use)
        unit = f"{config.UNIT_PREFIX}-reapply-{os.getpid()}-{next(REAPPLY_SEQ)}"
        pve.run([schedule.SYSTEMD_RUN, "--no-block", "--collect", "--quiet", f"--unit={unit}",
             "/bin/sh", "-c", f"for i in $(seq 60); do {shlex.join(guest.AFTER_READBACK)}; rc=$?; "
             '[ "$rc" -ne 75 ] && exit "$rc"; sleep 30; done; exit 75'], timeout=60)
        log.line(f"re-running the after-readback hook for {what}")
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        log.line(f"couldn't start the re-apply ({type(e).__name__}): the hook's next run or "
                 f"`{config.hint('redeploy')}` will")
        common.slack(f":x: {what} changed but the re-apply didn't start ({type(e).__name__}): {config.hint('redeploy')}",
              alert=True)
        return False


# ---- a two-slots template's data volume ---------------------------------------------------------------------------
# One volume (scsi1) that outlives every slot, on exactly one slot at a time: the new slot boots from its image alone
# and passes its baked check, then the old slot is stopped, the volume is reassigned to the new slot on the same node
# and storage (Proxmox's move_disk with target-vmid, `qm disk move --target-vmid`), and the new slot is started with it
# and checked in full. The invariants: the volume is never on two slots, never deleted (a slot holding it is never
# destroyed), and a slot found holding it is the active one, running or not. A handover cut off part-way leaves a
# marker in guests.json (`handover`), and the next run puts the volume back on the slot it came from (resume_handover).


def data_disk(cfg):
    """The data volume (scsi1) a VM's config holds, as a volume id, or None."""
    v = cfg.get("scsi1")
    return str(v).split(",", 1)[0] if v else None


def data_disks(cfg):
    """The scsiN (other than the root disk, scsi0) and unusedN volumes a slot's config holds, as volume ids: the data
    volume as scsi1, or left as unusedN by a reassign cut off part-way (or a disk added by hand). A slot holding any is
    never destroyed, with a dataVolume or not: `--destroy-unreferenced-disks` would take an unusedN with it."""
    return [str(v).split(",", 1)[0] for k, v in sorted(cfg.items())
            if v and (re.fullmatch(r"unused\d+", k) or (re.fullmatch(r"scsi\d+", k) and k != "scsi0"))]


def data_holder(slots, present):
    """The slot (VMID) of <present> that holds the data volume, or None. Both holding one is refused: something made
    or moved one by hand, and pvebakery can't tell which is the guest's data."""
    holders = [v for v in present if data_disk(slots[v].config())]
    if len(holders) > 1:
        raise instance.BuildFailed("refresh", "data volume", f"VMs {holders[0]} and {holders[1]} both have a data volume "
                                   "(scsi1); not touching either slot: keep the guest's one, and move or delete the "
                                   "other by hand (root)")
    return holders[0] if holders else None


def move_data(src, dst, log):
    """The data volume from stopped VM <src> to stopped VM <dst> as its scsi1, on their node and storage (POST
    move_disk with target-vmid: Proxmox renames the volume to <dst>'s and moves the config line in one task). The
    callers stop both first, stricter than Proxmox needs, so the volume is never in use on either side while it
    moves."""
    if src.node != dst.node:
        raise instance.BuildFailed("refresh", "handover", f"VM {src.vmid} is on {src.node} and VM {dst.vmid} on "
                                   f"{dst.node}: a data volume moves only within a node")
    pve.api_task(src.node, "create", src.api("/move_disk"), "--disk", "scsi1", "--target-vmid", str(dst.vmid),
                 "--target-disk", "scsi1", timeout=600)
    log.line(f"{src.name}: its data volume moved to VM {dst.vmid}")


def data_on(old, new):
    """Where the data volume is now: "old", "new", or None when neither config shows one (or either can't be read)."""
    try:
        o, n = data_disk(old.config()), data_disk(new.config())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return "old" if o and not n else "new" if n and not o else None


def start_with_data(g, activate=False, moved=True):
    """A slot started with the data volume: mounted (mount_data), the launch command, then the whole health check.
    <activate>: active (onboot, HA, replication) as soon as it runs, before its checks: a put-back's old slot, which
    was the active guest before and stays it even if a check then fails. <moved> False: the volume never left <g>; a
    slot found running then (a put-back before the old slot was stopped, or a resume after a kill right after the
    marker was written) has had its launch command, so it isn't run again on the live guest. mount_data still runs
    (idempotent: a slot HA restarted boots without the volume mounted if the mount fails, fstab's nofail)."""
    running = g.status() == "running"
    if not running:
        g.start()
    if activate:
        g.activate()
    g.mount_data()
    if running and not moved:
        g.log.line(f"{g.name}: still running with its data volume; its launch command not run again")
    else:
        g.launch_command()
    if not g.healthy():
        raise instance.BuildFailed("refresh", "health check", f"{g.name}: `{pipeline.health_command(g.lt)}` didn't pass "
                                   f"in {guest.HEALTH_TRIES} tries with the data volume")


def put_data_back(old, new, log):
    """The handover undone: <new> retired (out of HA, not started at boot, stopped) and kept for a look, the volume
    back on <old> (from <new> if it got there), and <old> started, active again (onboot, HA, replication) and checked.
    Returns what it did; raises BuildFailed (step `restore`) when it can't: the volume found on neither or both of
    them (then <new> is stopped all the same, best effort, and <old> isn't started, so the volume is never in use
    twice), a move back that fails, or <old> failing to start or pass its check (then it's left as far as it got,
    active). The guest may be down until someone looks; the caller keeps the marker."""
    where = data_on(old, new)
    if where is None:
        try:
            new.retire()
        except Exception as e:
            log.line(f"{new.name}: not stopped ({type(e).__name__}); stop it by hand")
        raise instance.BuildFailed("refresh", "restore", f"the data volume is on neither or both of VM {old.vmid} "
                                   f"and VM {new.vmid} (or their configs can't be read): VM {old.vmid} not started, "
                                   f"VM {new.vmid} stopped. Find the volume by hand before anything else (root: "
                                   "`qm config` on both; one in no config, or an unusedN, shows in `pvesm list`: "
                                   "attach it to one slot as scsi1, `qm set <vmid> --scsi1 <volume>`); never delete "
                                   "the marker before it's that slot's scsi1, since a refresh would then destroy what "
                                   "it takes for an empty slot. The next run tries the put-back again")
    new.retire()   # out of HA first (it may have got there), so nothing starts it again beside the old one
    if where == "new":
        new.drop_replicas()
        move_data(new, old, log)
    start_with_data(old, activate=True, moved=where == "new")
    log.line(f"{old.name}: active again with its data volume")
    return f"the data volume back on VM {old.vmid}, which runs again; VM {new.vmid} stopped, kept for a look"


def handover_data(lt, new, old, name, image, state, cur, now, log):
    """The data volume from slot <old> (running or not) to the new slot <new> (running, baked check passed, not yet
    active): <old>'s replicas dropped while it still runs, so a replication target that's offline fails it before
    anything stops (then <old> is replicated again and still runs, <new> is stopped, held); then <old> retired (out of
    HA, not started at boot, shut down), <new> stopped, the volume moved, <new> started with it and checked in full
    (start_with_data). Returns the seconds the guest was down.
    A marker in guests.json first (none, no stop: a refresh that can't record it changes nothing), so a run cut off
    here is put back by the next one (resume_handover). Anything failing after the marker puts the volume back
    (put_data_back), SIGTERM ignored until it's done, and raises BuildFailed step `handover` (held); the marker is
    cleared only once that put-back worked. A put-back that fails too raises step `restore` (not held: the marker
    makes the next run try it again), or the stop it was, so the run still ends."""
    def give_up(e, why):
        """Before anything stopped: <new> retired (stopped, kept for a look), <old> as it was."""
        try:
            new.retire()
        except Exception as e2:
            log.line(f"{new.name}: not stopped ({type(e2).__name__}); stop it by hand")
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
            raise e
        return instance.BuildFailed("refresh", "handover" if why else "state", why or (
            f"VM {old.vmid} not stopped: guests.json not writable ({type(e).__name__}), so a handover cut off "
            f"couldn't be found; it runs {cur.get('image')} as before"))

    # Its replication jobs gone before the volume leaves it (they name its old volume id), first, while it still
    # runs: one that can't be removed (a target offline) then costs no downtime.
    try:
        old.drop_replicas()
    except BaseException as e:
        if lt.get("replicate"):
            try:
                old.replicate(True)
            except Exception as e2:
                log.line(f"{old.name}: replication not set up again ({type(e2).__name__}); the next run tries")
        raise give_up(e, f"VM {old.vmid}'s replication jobs couldn't be removed "
                         f"({getattr(e, 'detail', None) or type(e).__name__}): nothing stopped, VM {old.vmid} runs "
                         f"{cur.get('image')} as before, VM {new.vmid} stopped") from None
    state[name] = dict(cur, handover={"from": old.vmid, "to": new.vmid, "image": image, "at": times.stamp(now)})
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        state[name] = cur
        if lt.get("replicate"):
            try:
                old.replicate(True)
            except Exception as e2:
                log.line(f"{old.name}: replication not set up again ({type(e2).__name__}); the next run tries")
        raise give_up(e, None) from None
    down = time.monotonic()
    try:
        old.retire()
        new.stop()
        move_data(old, new, log)
        start_with_data(new)
    except BaseException as e:
        log.line(f"{name}: the data volume's handover failed ({e}); putting it back on VM {old.vmid}")
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)   # finish the put-back even if stopped now
        try:
            try:
                done = put_data_back(old, new, log)
            except BaseException as e2:
                # Not held (step restore, as a same-identity put-back that failed): the marker makes the next run try
                # the put-back again. A stop stays a stop, so the run ends here.
                r = instance.BuildFailed("refresh", "restore", f"the data volume's handover to VM {new.vmid} on "
                                         f"{image} failed and putting it back failed too ({type(e2).__name__}: "
                                         f"{getattr(e2, 'detail', e2)}); the guest may be down")
                raise recovery.restore_failed(e, r) from None
            state[name] = cur   # put back: the marker goes
            try:
                common.write_json(guest.guests_path(), state)
            except OSError as e3:   # the next run finds the volume on the old slot and only says so
                log.line(f"{name}: the handover's marker not cleared ({type(e3).__name__})")
        finally:
            signal.signal(signal.SIGTERM, previous)
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
            raise
        raise instance.BuildFailed("refresh", "handover", f"VM {new.vmid} on {image}: "
                                   f"{getattr(e, 'detail', None) or type(e).__name__}; {done}") from None
    return round(time.monotonic() - down)


def resume_handover(lt, name, cur, state, log):
    """guests.json holds a data volume handover's marker: the run that wrote it was cut off (SIGKILL, a node reboot).
    Whatever it got to, the volume goes back on the slot it came from, which runs again (put_data_back), as a
    same-identity swap's resume puts its old disk back; the next refresh tries the image again. Always raises
    BuildFailed (step `resume`, never held) saying what it found and did; a put-back that fails keeps the marker."""
    h = cur["handover"]
    if lt["refresh"] != "two-slots" or not lt.get("dataVolume"):
        raise instance.BuildFailed("refresh", "resume", f"a data volume handover from VM {h.get('from')} to VM "
                                   f"{h.get('to')} was cut off, but the template no longer has a two-slots dataVolume: "
                                   "nothing touched. Find scsi1 by hand (root, `qm config`), then delete the row's "
                                   "`handover` from guests.json")
    old, new = guest.Guest(lt, h["from"], log), guest.Guest(lt, h["to"], log)
    for g in (old, new):
        g.node = launch.guest_node(g.vmid) if g.exists() else None
        if not g.node or not g.ours():
            raise instance.BuildFailed("refresh", "resume", f"a data volume handover from VM {old.vmid} to VM "
                                       f"{new.vmid} was cut off, and VM {g.vmid} is missing, on an offline node or "
                                       "not ours: nothing touched; the marker in guests.json stays (once it's "
                                       "settled by hand, delete the row's `handover`)")
    log.line(f"{name}: a data volume handover onto {h.get('image')} ({times.shown_time(h.get('at'))}) was cut off; "
             f"putting it back on VM {old.vmid}")
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)   # finish the put-back even if stopped now
    try:
        done = put_data_back(old, new, log)
    except Exception as e:
        raise instance.BuildFailed("refresh", "resume", "the cut-off handover not put back: "
                                   f"{getattr(e, 'detail', None) or type(e).__name__}") from None
    finally:
        signal.signal(signal.SIGTERM, previous)
    state[name] = {k: v for k, v in cur.items() if k != "handover"}
    state[name]["active"] = old.vmid
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        done += f"; the marker not cleared ({type(e).__name__}), so the next run checks again"
    raise instance.BuildFailed("refresh", "resume", f"a handover onto {h.get('image')} was cut off: {done}; the next "
                               "refresh tries the image again")
