"""pvebakery.twoslots: a two-slots swap's handover: the key read back, the after-readback hook run, the
new slot's handoverCheck, and the re-apply after a run; and a data volume handed from the old slot to the new one.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import itertools
import os
import re
import shlex
import subprocess
import time

from pvebakery import common, config, guest, instance, launch, pipeline, pve, recovery, schedule, times, units


def clock_hms():
    """The time now, HH:MM:SSZ (UTC), for a handover's times in the ✅."""
    return times.stamp(times.utc_now(), "%H:%M:%S")


HANDOVER_SEQ = itertools.count(1)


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
        pve.run([schedule.SYSTEMD_RUN, "--wait", "--collect", "--quiet", "--expand-environment=no",
                 # A name per call: a unit whose wait timed out may still run when this run's next swap starts one
                 f"--unit={config.UNIT_PREFIX}-handover-{os.getpid()}-{next(HANDOVER_SEQ)}",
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


def notify_argv(text):
    """The command a unit runs to post <text> as an alert (`pvebakery notify --alert`, through notify.backend as this
    run would): this copy's entry, as the units run it, with the site config this run read, named, since a unit
    started by systemd-run doesn't inherit $PVEBAKERY_CONFIG."""
    conf = ["--config", os.path.abspath(config.CONFIG_FILE)] if config.CONFIG_FILE else []
    return ["/usr/bin/python3", "-I", units.entry(), *conf, "notify", "--alert", text]


RC_MARK = "\x00rc\x00"   # where reapply()'s alert names the hook's exit status (no hint or name holds a NUL)


def reapply(log, names=None):
    """A key that something reads through the after-readback hook changed and wasn't applied during the run: run the
    hook now, as hints.redeploy's command does, in a unit of its own so this run doesn't wait for it. <names>: the
    components it's for (log.read_back's, unless given). Returns whether the unit started. The hook run that started
    this refresh may still hold its lock (exit 75): retried every 30 s for 30 minutes, then given up with an alert
    (the unit runs notify_argv, since this run has moved on by then). Exit 76, this node isn't the runner any more
    (the runner moved since this refresh began), needs nothing: the new runner runs the hook once when it takes
    over, this key included. Any other exit but 0 is alerted too, with its status. The unit runs this release's own
    entry, which install.sh's process scan doesn't see inside `sh -c`: an upgrade keeps the release it replaces, so
    only a second upgrade within the 30 minutes could prune it, and then the alert can't post. A two-slots swap
    doesn't wait for this: handover() applies before the old slot stops, and this runs for what that didn't apply: a
    slot's key made with no slot running (so nothing is cut off until it runs) or, at once, the old slot's key put
    back after a failed handover. Until it runs the readers keep the key they have, and the hook's next run catches
    up."""
    what = ', '.join(sorted(set(log.read_back if names is None else names)))
    if not guest.AFTER_READBACK:   # hooks.after_readback null: nothing to re-apply
        return True
    try:
        # A unit name per call: handover() and the run's end can each start one, and the first may still be looping
        # on the hook's lock when the second starts (systemd-run refuses a name in use)
        unit = f"{config.UNIT_PREFIX}-reapply-{os.getpid()}-{next(REAPPLY_SEQ)}"
        gave_up = shlex.join(notify_argv(f":x: {what} changed but the re-apply gave up: the after-readback hook was "
                                         f"still busy (exit 75) after 30 minutes: {config.hint('redeploy')}"))
        # Any other exit but 0 or 76 is alerted too, since --collect removes the failed unit and nothing else would
        # say so: its text names the hook's exit status, spliced in by the shell where shlex.join left a placeholder
        failed = shlex.join(notify_argv(f":x: {what} changed but the re-apply failed: the after-readback hook exited "
                                        f"{RC_MARK}: {config.hint('redeploy')}")).replace(RC_MARK, "'\"$rc\"'")
        pve.run([schedule.SYSTEMD_RUN, "--no-block", "--collect", "--quiet", "--expand-environment=no",
                 f"--unit={unit}", "/bin/sh", "-c",
                 f"for i in $(seq 60); do {shlex.join(guest.AFTER_READBACK)}; rc=$?; "
                 f'[ "$rc" -ne 75 ] && break; sleep 30; done; case "$rc" in 0|76) exit "$rc" ;; '
                 f'75) {gave_up}; exit 75 ;; esac; {failed}; exit "$rc"'], timeout=60)
        log.line(f"re-running the after-readback hook for {what}")
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        common.slack(f":x: {what} changed but the re-apply didn't start ({type(e).__name__}): {config.hint('redeploy')}",
              alert=True)
        return False


# ---- a two-slots template's data volume ---------------------------------------------------------------------------
# One volume (scsi1) that outlives every slot, on exactly one slot at a time: the new slot boots from its image alone
# and passes its baked check, then the old slot is stopped, the volume is reassigned to the new slot on the same node
# and storage (Proxmox's move_disk with target-vmid, `qm disk move --target-vmid`), and the new slot is started with it
# and checked in full. The invariants: the volume is never on two slots, never deleted (a slot holding it is never
# destroyed), and a slot found holding it is the active one, running or not. A handover cut off part-way leaves a
# marker in guests.json (`handover`), and the next run keeps the volume on the new slot if it has it and passes its
# whole health check there, or else puts it back on the slot it came from (resume_handover). The marker also records
# which slot a run last started with the volume (`started`) and which ran its launch command with it (`launched`), so
# a resume runs that command only when a run started the slot and it hasn't run since (start_with_data). It can't see
# a boot outside pvebakery (HA restarting a slot after a node reboot): then, as for any guest HA restarts, the whole
# health check is what catches a slot whose launch command didn't run. A handover whose new slot failed is marked
# `failed`, so a resume never keeps that slot.

# Every config key that holds a disk: Proxmox's four buses, the EFI and TPM state disks, and a detached volume.
DISK_KEY = re.compile(r"(?:ide|sata|scsi|virtio)\d+|efidisk0|tpmstate0|unused\d+")


def data_disk(cfg):
    """The data volume (scsi1) a VM's config holds, as a volume id, or None."""
    v = cfg.get("scsi1")
    return str(v).split(",", 1)[0] if v else None


def data_disks(cfg):
    """Every volume a slot's config holds besides its root disk (scsi0) and its cloud-init drive (ide2), as volume
    ids: the data volume as scsi1, one a reassign cut off part-way left as unusedN, or a disk added by hand on any bus
    (virtioN, sataN, ideN, scsiN, efidisk0, tpmstate0). A CD-ROM line (media=cdrom: an ISO or none) isn't the slot's
    own volume. A slot holding any is never destroyed, with a dataVolume or not: `--destroy-unreferenced-disks` (and
    the destroy itself) would take it with the slot."""
    return [str(v).split(",", 1)[0] for k, v in sorted(cfg.items())
            if v and DISK_KEY.fullmatch(k) and k not in ("scsi0", "ide2") and "media=cdrom" not in str(v)]


NEVER_ATTACH = ("never `qm set` a volume onto a VMID its name (`vm-<vmid>-disk-N`) doesn't name: Proxmox deletes "
                "every disk named for a VM with that VM, so a later destroy of that slot would take the guest's data. "
                "Unsure: stop, and destroy neither slot")


def attach_advice(holder, key, vol):
    """By-hand advice (root) for making volume <vol>, which VM <holder>'s config holds as <key>, a slot's scsi1,
    without ever attaching it to a VMID its name doesn't name: a reassign (`qm disk move` with --target-vmid renames
    it to its new owner), or `qm set` on the VM it's named for only."""
    m = re.search(r"(?:^|[:/])vm-(\d+)-", vol)
    same = (f"; to keep it on VM {holder}, whose name it has: `qm set {holder} --scsi1 {vol}`"
            if m and m.group(1) == str(holder) else "")
    return (f"to make it the scsi1 of the other slot, reassign it: `qm disk move {holder} {key} --target-vmid <vmid> "
            f"--target-disk scsi1` (Proxmox renames it to that slot's){same}; {NEVER_ATTACH}")


def data_holder(slots, present):
    """The slot (VMID) of <present> that holds the data volume (scsi1), or None. Both holding one is refused:
    something made or moved one by hand, and pvebakery can't tell which is the guest's data. So is neither holding one
    while a slot holds an unusedN volume (a reassign cut off, or a volume detached by hand): the new slot would get a
    new, blank volume while the guest's data may be that one. Each refusal comes before anything changes."""
    cfgs = {v: slots[v].config() for v in present}
    holders = [v for v in present if data_disk(cfgs[v])]
    if len(holders) > 1:
        raise instance.BuildFailed("refresh", "data volume", f"VMs {holders[0]} and {holders[1]} both have a data volume "
                                   "(scsi1); not touching either slot: keep the guest's one, and move or delete the "
                                   "other by hand (root)")
    if holders:
        return holders[0]
    loose = [(v, k, str(vol).split(",", 1)[0]) for v in present for k, vol in sorted(cfgs[v].items())
             if vol and re.fullmatch(r"unused\d+", k)]
    if loose:
        v, k, vol = loose[0]
        raise instance.BuildFailed("refresh", "data volume", f"no slot holds a data volume as scsi1, but VM {v} holds "
                                   f"{vol} as {k} (a reassign cut off, or detached by hand); nothing changed, so no "
                                   "new, blank volume is made beside it. If it's the guest's data (root): "
                                   f"{attach_advice(v, k, vol)}. Then "
                                   f"`{config.hint('refresh', name=slots[v].lt['name'])}` hands it over (this "
                                   "refusal holds the template). If it isn't, remove it by hand")
    return None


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


def marker_note(state, name, log):
    """note(key, vmid): records in <name>'s handover marker (state[name]["handover"], written to guests.json) that a
    run started slot <vmid> with the data volume (key `started`: its launch command not yet run in that boot, so a
    `launched` naming it goes) or ran its launch command with it (key `launched`). Best effort: a write that fails is a
    log line, and a resume then runs the new slot's launch command, and skips a running old slot's (as before)."""
    def note(key, vmid):
        h = (state.get(name) or {}).get("handover")
        if not isinstance(h, dict):
            return
        if key == "started" and h.get("launched") == vmid:
            del h["launched"]
        h[key] = vmid
        try:
            common.write_json(guest.guests_path(), state)
        except OSError as e:
            log.line(f"{name}: the handover's marker not updated ({key} VM {vmid}: {type(e).__name__})")
    return note


def start_with_data(g, activate=False, launched=False, note=None):
    """A slot started with the data volume: mounted (mount_data), the launch command, then the whole health check.
    <activate>: active (onboot, HA, replication) as soon as it runs, before its checks: a put-back's old slot, which
    was the active guest before and stays it even if a check then fails (a `haRule` it can't join is only logged: it
    never stops a put-back). <launched>: a slot found running has had its launch command with the volume in this boot
    (the caller knows from the marker), so it isn't run again on the live guest. <note>: marker_note's, so the
    marker says when the slot was started and when its launch command ran. mount_data always runs
    (idempotent: a slot HA restarted boots without the volume mounted if the mount fails, fstab's nofail)."""
    running = g.status() == "running"
    if not running:
        if note:
            note("started", g.vmid)
        g.start()
    if activate:
        g.activate(rule_required=False)
    g.mount_data()
    if running and launched:
        g.log.line(f"{g.name}: still running with its data volume; its launch command not run again")
    else:
        g.launch_command()
        if note:
            note("launched", g.vmid)
    if not g.healthy():
        raise instance.BuildFailed("refresh", "health check", f"{g.name}: `{pipeline.health_command(g.lt)}` didn't pass "
                                   f"in {guest.HEALTH_TRIES} tries with the data volume")


def known_stopped(g):
    """Whether <g> is known to be stopped: False too when its status can't be read."""
    try:
        return g.status() == "stopped"
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return False


def put_data_back(old, new, log, h=None, note=None):
    """The handover undone: <new> retired (out of HA, not started at boot, stopped) and kept for a look, the volume
    back on <old> (from <new> if it got there), and <old> started, active again (onboot, HA, replication) and checked.
    <h>: the handover's marker, which says whether <old>, found running with the volume, has run its launch command in
    this boot: it has unless the marker says a run started it (a put-back cut off, or failed, before its launch
    command) and doesn't say it ran the command since. <note>: marker_note's, to record it this time.
    Returns what it did; raises BuildFailed (step `restore`) when it can't: the volume found on neither or both of
    them (then <new> is stopped all the same, best effort, and <old> isn't started, so the volume is never in use
    twice), a move back that fails, or <old> failing to start or pass its check (then it's left as far as it got,
    active; not started at all with the volume still in its config, the alert says where a reassign that failed
    half-way may have left it). The guest may be down until someone looks; the caller keeps the marker."""
    where = data_on(old, new)
    if where is None:
        try:
            new.retire()
        except Exception as e:
            log.line(f"{new.name}: not stopped ({type(e).__name__}); stop it by hand")
        raise instance.BuildFailed("refresh", "restore", f"the data volume is on neither or both of VM {old.vmid} "
                                   f"and VM {new.vmid} (or their configs can't be read): VM {old.vmid} not started, "
                                   f"VM {new.vmid} stopped. Find the volume by hand before anything else (root: "
                                   "`qm config` on both; one in no config shows in `pvesm list` as vm-<vmid>-disk-N: "
                                   "`qm rescan --vmid <that vmid>` adds it there as unusedN, then `qm set <that vmid> "
                                   f"--scsi1 <volume>` on the VM it's named for, or `qm disk move` it to the other; "
                                   f"{NEVER_ATTACH}); never delete the marker before it's a slot's scsi1, since a "
                                   "refresh would then destroy what it takes for an empty slot. The next run tries the "
                                   "put-back again")
    # The order is safe whether or not <new> has replication jobs by now (it gets them only from activate(), after a
    # handover that worked, so a resume can meet them): retire() takes it out of HA first (so nothing starts it again
    # beside the old one), stops it and deletes its jobs; drop_replicas() then waits until they're gone, with the
    # volume still <new>'s, as handover_data drops <old>'s before it moves. A job still there after REPLICA_DROP_WAIT
    # (a target offline) fails the put-back before the move: the volume stays on <new>, nothing is started (never in
    # use twice), and the marker stays for the next run.
    new.retire()
    if where == "new":
        new.drop_replicas()
        move_data(new, old, log)
    h = h or {}
    launched = where == "old" and not (h.get("started") == old.vmid and h.get("launched") != old.vmid)
    try:
        start_with_data(old, activate=True, launched=launched, note=note)
    except Exception as e:
        if where != "old" or not known_stopped(old):
            raise
        why = getattr(e, "detail", None) or str(getattr(e, "stderr", None) or e).strip()[-300:] or type(e).__name__
        raise instance.BuildFailed("refresh", "restore", f"VM {old.vmid} isn't running ({why}). If its start task says "
                                   f"its volume (scsi1) does not exist, the volume may now be named for VM {new.vmid}: "
                                   "destroy neither slot, and follow docs/tree.md, \"If the old slot won't "
                                   "start\"") from e
    log.line(f"{old.name}: active again with its data volume")
    return f"the data volume back on VM {old.vmid}, which runs again; VM {new.vmid} stopped, kept for a look"


def handover_data(lt, new, old, name, image, state, cur, now, log, row=None, serving=True):
    """The data volume from slot <old> (running, or already stopped: not <serving>) to the new slot <new> (running,
    baked check passed, not yet active): both asked for their node again (HA may have moved one in the minutes the new
    slot took; on two nodes nothing of <old>'s changes, step `node`, and the next run makes the new slot beside the
    volume); <old>'s replicas dropped before it's stopped, so a replication target that's offline fails it before
    anything stops (then <old> is replicated again and as it was, <new> is stopped, held if <serving>, a stop kept
    waiting meanwhile); then <old> retired (out of HA, not started at boot, shut down), <new>
    stopped, the volume moved, <new> started with it and checked in full (start_with_data). Returns the seconds the
    guest was down.
    A marker in guests.json first (with <row>, the guests.json row the caller records once this returns, for a resume
    that finds the handover done) (none, no stop: a refresh that can't record it changes nothing), so a run cut off
    here is put back by the next one (resume_handover). Anything failing after the marker puts the volume back
    (put_data_back), a stop kept waiting until it's done, and raises BuildFailed step `handover` (held); the marker is
    cleared only once that put-back worked. A put-back that fails too raises step `restore` (not held: the marker
    makes the next run try it again), or the stop it was, so the run still ends."""
    as_before = f"runs {cur.get('image')} as before" if serving else "is stopped, as before this refresh"

    def give_up(e, why, step="handover"):
        """Before anything stopped: <new> retired (stopped, kept for a look), <old> as it was."""
        try:
            new.retire()
        except Exception as e2:
            log.line(f"{new.name}: not stopped ({type(e2).__name__}); stop it by hand")
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
            raise e
        # With <old> already stopped, step `create`: no "still runs", and no hold, as any new slot that fails then. Each
        # run in the window makes a slot again until it works: a hold would leave the guest down after, say, an offline
        # replication target is back, until the next image.
        return instance.BuildFailed("refresh", (step if serving else "create") if why else "state", why or (
            f"VM {old.vmid} not stopped: guests.json not writable ({type(e).__name__}), so a handover cut off "
            f"couldn't be found; it {as_before}"))

    old.follow()
    new.follow()
    if old.node != new.node:   # step `node`: not held, since the next run makes the new slot where the volume is
        with recovery.stop_deferred():   # a stop now waits until the cleanup is done
            raise give_up(None, f"VM {old.vmid} is on {old.node} now and the new slot, VM {new.vmid}, on {new.node}: "
                                f"HA moved one while VM {new.vmid} was made, and a data volume moves only within a "
                                f"node. Nothing stopped, VM {old.vmid} {as_before}, VM {new.vmid} stopped; the next "
                                f"refresh makes the new slot beside VM {old.vmid}", "node")
    # Its replication jobs gone before the volume leaves it (they name its old volume id), first, before it's
    # stopped (if it runs): one that can't be removed (a target offline) then costs no downtime.
    try:
        old.drop_replicas()
    except BaseException as e:
        with recovery.stop_deferred():   # a stop now waits until the cleanup is done
            if lt.get("replicate"):
                try:
                    old.replicate(True)
                except Exception as e2:
                    log.line(f"{old.name}: replication not set up again ({type(e2).__name__}); the next run tries")
            raise give_up(e, f"VM {old.vmid}'s replication jobs couldn't be removed "
                             f"({getattr(e, 'detail', None) or type(e).__name__}): nothing stopped, VM {old.vmid} "
                             f"{as_before}, VM {new.vmid} stopped") from None
    state[name] = dict(cur, handover={"from": old.vmid, "to": new.vmid, "image": image, "at": times.stamp(now),
                                      **({"row": row} if row else {})})
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        with recovery.stop_deferred():   # a stop now waits until the cleanup is done
            state[name] = cur
            if lt.get("replicate"):
                try:
                    old.replicate(True)
                except Exception as e2:
                    log.line(f"{old.name}: replication not set up again ({type(e2).__name__}); the next run tries")
            raise give_up(e, None) from None
    note = marker_note(state, name, log)
    down = time.monotonic()
    try:
        old.retire()
        new.stop()
        move_data(old, new, log)
        start_with_data(new, note=note)
    except BaseException as e:
        with recovery.stop_deferred():   # a stop now waits until the put-back is done
            log.line(f"{name}: the data volume's handover failed ({e}); putting it back on VM {old.vmid}")
            note("failed", new.vmid)   # a resume then puts it back, never keeps the slot that failed
            try:
                done = put_data_back(old, new, log, state[name].get("handover"), note)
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
            if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
                raise
            raise instance.BuildFailed("refresh", "handover", f"VM {new.vmid} on {image}: "
                                       f"{getattr(e, 'detail', None) or type(e).__name__}; {done}") from None
    return round(time.monotonic() - down)


def keep_handover(lt, name, cur, state, old, new, h, note, log):
    """A cut-off handover that may have finished: <new> holds the data volume and runs. Kept as the active slot, the
    handover done, if its whole health check passes there (the volume mounted, its launch command first if the marker
    says a run started it and the command hasn't run since); then <old> is retired (it no longer holds the volume),
    <new> made active and the row the run would have written recorded. Returns the ✅'s summary, or None (the check
    failed or couldn't run: the caller puts the volume back). Raises BuildFailed (step `resume`) when the row can't be
    written: nothing is moved then, and the marker stays for the next run to check again."""
    try:
        new.mount_data()
        # Only when the marker says a run started it and its launch command hasn't run since: one the marker can't
        # speak for (an older marker, a note that couldn't be written) is taken as launched, as a running old slot
        # is, so a launch command that isn't idempotent never runs twice on the live guest; the health check follows.
        if h.get("started") == new.vmid and h.get("launched") != new.vmid:
            new.launch_command()
            note("launched", new.vmid)
        ok = new.healthy()
    except instance.BuildFailed as e:
        if e.stage == "stopped":
            raise
        ok, why = False, f"{e.step}: {e.detail}"
    except Exception as e:   # anything else (a malformed agent reply, say): not kept, so the put-back still runs
        ok, why = False, type(e).__name__
    else:
        why = f"`{pipeline.health_command(lt)}` didn't pass in {guest.HEALTH_TRIES} tries"
    if not ok:
        log.line(f"{name}: VM {new.vmid} holds the data volume but isn't kept ({why}); putting it back on VM "
                 f"{old.vmid}")
        return None
    for what, step in ((f"VM {old.vmid} not retired", old.retire), (f"VM {new.vmid} not in HA/replication yet",
                                                                     new.activate)):
        try:
            step()
        except instance.BuildFailed as e:
            if e.stage == "stopped":
                raise
            log.line(f"{name}: {what} ({e.detail}); the next run tries")
        except Exception as e:
            log.line(f"{name}: {what} ({type(e).__name__}); the next run tries")
    state[name] = h.get("row") or {"active": new.vmid, "image": h.get("image"), "at": h.get("at"),
                                   "previous": {"vmid": old.vmid, "image": cur.get("image")}}
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        state[name] = cur
        raise instance.BuildFailed("refresh", "resume", f"VM {new.vmid} runs {h.get('image')} with the data volume "
                                   f"and passed its health check, but guests.json still can't be written "
                                   f"({type(e).__name__}); nothing moved, and the next run checks it again") from None
    return (f"{name} refreshed: a handover onto {h.get('image')} ({times.shown_time(h.get('at'))}) finished but "
            f"wasn't recorded: VM {new.vmid} runs it with the data volume and passed its health check, so it's kept; "
            f"VM {old.vmid} ({cur.get('image')}) stopped for rollback")


def resume_handover(lt, name, cur, state, log):
    """guests.json holds a data volume handover's marker: the run that wrote it was cut off (SIGKILL, a node reboot),
    or finished but couldn't record it. A new slot that holds the volume, runs and passes its whole health check is
    kept (keep_handover: the handover done, a ✅). Otherwise, whatever it got to, the volume goes back on the slot it
    came from, which runs again (put_data_back), as a same-identity swap's resume puts its old disk back; the next
    refresh tries the image again. That raises BuildFailed (step `resume`, never held) saying what it found and did; a
    put-back that fails keeps the marker."""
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
    note = marker_note(state, name, log)
    if not h.get("failed") and data_on(old, new) == "new" and new.status() == "running":
        kept = keep_handover(lt, name, cur, state, old, new, h, note, log)
        if kept:
            return kept
    with recovery.stop_deferred():   # a stop now waits until the put-back is done
        log.line(f"{name}: a data volume handover onto {h.get('image')} ({times.shown_time(h.get('at'))}) was cut "
                 f"off; putting it back on VM {old.vmid}")
        try:
            done = put_data_back(old, new, log, h, note)
        except Exception as e:
            raise instance.BuildFailed("refresh", "resume", "the cut-off handover not put back: "
                                       f"{getattr(e, 'detail', None) or type(e).__name__}") from None
        state[name] = {k: v for k, v in cur.items() if k != "handover"}
        state[name]["active"] = old.vmid
        try:
            common.write_json(guest.guests_path(), state)
        except OSError as e:
            done += f"; the marker not cleared ({type(e).__name__}), so the next run checks again"
        raise instance.BuildFailed("refresh", "resume", f"a handover onto {h.get('image')} was cut off: {done}; the "
                                   "next refresh tries the image again")
