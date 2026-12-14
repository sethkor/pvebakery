"""pvebakery.twoslots: a two-slots swap's handover: the key read back, the after-readback hook run, the
new slot's handoverCheck, and the re-apply after a run.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import itertools
import os
import shlex
import subprocess
import time

from pvebakery import common, config, guest, instance, pve, schedule, times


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
