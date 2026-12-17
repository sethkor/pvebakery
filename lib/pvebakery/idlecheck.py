"""pvebakery.idlecheck: a launch template's idleCheck: before a refresh stops or swaps a running guest, a command in the
guest (through its agent; a container's through pct exec) says whether it's idle. A busy guest waits for the next
window, and after idleCheck.maxSkips windows it still isn't forced: a ⚠️ a day says so instead.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import datetime
import os
import shlex
import subprocess

from pvebakery import common, config, guest, instance, launch, schedule, times

IDLE_EXEC = 120          # one idleCheck, at most: a slow or hung one counts as busy
# The guest-side limit (coreutils timeout, then SIGKILL KILL_AFTER s later): under IDLE_EXEC, so a hung check is
# killed in the guest and its exit comes back before the exec gives up. The agent can't kill what outlives the exec.
IDLE_GUEST = 100
IDLE_KILL_AFTER = 5
TIMED_OUT = 124          # timeout's exit when it had to stop the command (or the command's own 124)
KILLED = 137             # 128 + SIGKILL: -k's kill of a command that outlived the stop (or any other SIGKILL)
IDLE_MAX_SKIPS = 7       # idleCheck.maxSkips's default: the windows a refresh waits before it says so
# Two skips closer than this are one window: the daily timer runs twice a night (02:15 and 03:00), and a window that
# opens during a run gets its guest again at the run's end.
IDLE_GAP = datetime.timedelta(hours=12)
ROTATION_KEEP = datetime.timedelta(days=2)   # a rotation is checked once a day: a count older than this has ended


def idle_path():
    """{name: {skips, first, last[, rotation]}} (note_skip's rows): beside guests.json and holds.json, so a busy
    guest never changes its row."""
    return os.path.join(os.path.dirname(guest.guests_path()), "idle.json")


def idle_probe(lt, vmid, lxc, log):
    """(idle, why, asked) for guest <vmid>: its idleCheck command, run where it is now (HA may have moved it). A guest
    that doesn't exist, isn't running, isn't ours or can't be placed is idle and not asked (<asked> False): there's
    nothing to interrupt, and the refresh's own checks refuse what they refuse. Not knowing (an agent error, a check
    that ran out of time) is busy, as a runner whose state can't be read is."""
    try:
        where = launch.guest_node(vmid)
        if not where:
            return True, None, False
        g = (guest.CtGuest if lxc else guest.Guest)(lt, vmid, log)
        g.node = where
        if not g.ours() or g.status() != "running":
            return True, None, False
        code, out, err = g.exec(idle_script(lt["idleCheck"]["command"]), IDLE_EXEC, "idle check")
    except instance.BuildFailed as e:
        if e.stage == "stopped":   # systemd stopping the run: the run ends here
            raise
        return False, f"not known: {e.detail}", True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, RuntimeError, ValueError,
            KeyError) as e:
        return False, f"not known ({type(e).__name__})", True
    if code == 0:
        return True, None, True
    said = common.tail(err or out or "", 1).strip()
    # The guest's exit alone can't tell timeout's stop from the check's own 124, or -k's SIGKILL from any other:
    # both readings are given. Either way it's busy.
    what = (f"no answer in {IDLE_EXEC} s" if code is None
            else f"exit {code}: stopped after {IDLE_GUEST} s, or the check's own {code}" if code == TIMED_OUT
            else f"exit {code}: SIGKILLed, by timeout if it ignored its stop at {IDLE_GUEST} s, or by something else "
                 "(out of memory, say)" if code == KILLED
            else f"exit {code}")
    return False, what + (f": {said[:200]}" if said else ""), True


def idle_script(command):
    """The idleCheck <command> under the guest's own `timeout`, so one that hangs dies with the check rather than
    staying behind in the guest, one more each run. A guest without `timeout` runs it as it is."""
    q = shlex.quote(command)
    return (f"if command -v timeout >/dev/null 2>&1; then\n"
            f"  exec timeout -k {IDLE_KILL_AFTER} {IDLE_GUEST} bash -c {q}\nfi\nexec bash -c {q}\n")


def note_skip(name, now, log, rotation=False):
    """One more window <name> waited in (none if the last was under IDLE_GAP ago); returns (skips, first). <rotation>:
    the swap it waits for is a secret rotation's, which forget_idle keeps while the rotation is still pending. Not
    writable (no quorum): counted from what was there, and the next run tries again."""
    try:
        rec = common.load_json(idle_path())
    except ValueError:
        rec = {}
    except OSError:
        rec = None
    row = (rec or {}).get(name)
    row = row if isinstance(row, dict) and isinstance(row.get("skips"), int) else None
    stamp = times.stamp(now)
    if row and row.get("last"):
        try:
            if times.as_utc(now) - times.read_time(row["last"]) < IDLE_GAP:
                return row["skips"], row.get("first") or stamp
        except (TypeError, ValueError):
            pass
    row = {"skips": (row["skips"] if row else 0) + 1, "first": (row or {}).get("first") or stamp, "last": stamp,
           **({"rotation": True} if rotation else {})}
    if rec is not None:
        rec[name] = row
        try:
            common.write_json(idle_path(), rec)
        except OSError as e:
            log.line(f"refresh {name}: idle.json not written ({type(e).__name__}); the window not counted")
    return row["skips"], row["first"]


def forget_idle(name, log, now=None):
    """<name> was refreshed or is up to date: its count of busy windows ends. Best effort, and a write only when
    there was one. <now>: called because the guest is up to date, which a pending secret rotation's guest also is on
    the runs that don't check its secrets (one a day, secretprints.SECRETS_CHECK_GAP): a rotation's count is kept
    then, unless its last busy window was over ROTATION_KEEP ago (the drift is gone, or the rotation was made)."""
    try:
        rec = common.load_json(idle_path())
        row = rec.get(name)
        if now is not None and isinstance(row, dict) and row.get("rotation"):
            try:
                if times.as_utc(now) - times.read_time(row["last"]) < ROTATION_KEEP:
                    return
            except (KeyError, TypeError, ValueError):
                pass
        if rec.pop(name, None) is not None:
            common.write_json(idle_path(), rec)
            log.line(f"refresh {name}: its count of busy windows cleared")
    except (OSError, ValueError, AttributeError) as e:
        log.line(f"refresh {name}: its count of busy windows not cleared ({type(e).__name__})")


def idle_gate(lt, name, cur, image, lxc, now, log, by_name=False, skip=False, rotation=False, vmids=None):
    """True if the refresh of <name> onto <image> may stop or swap its running guest now: the template has no
    idleCheck, <skip> (`refresh --force`), or the check passes in every running guest of the template (each of its
    VMIDs, not guests.json's `active`: a two-slots refresh retires whichever slot runs, and a guest whose row was lost
    is asked all the same; one that isn't running, a first launch's above all, isn't asked). Else False, said in the
    log: a scheduled run counts the window (note_skip) and, from maxSkips on, posts a ⚠️ a day that it still isn't
    forced; a refresh asked for by name (<by_name>) counts nothing and says how to force it. <vmids>: only these
    guests asked (a two-slots handover asks the slot holding the data volume again shortly before it stops it)."""
    ic = lt.get("idleCheck")
    if not ic:
        return True
    word = "CT" if lxc else "VM"
    if skip:
        log.line(f"{name}: idleCheck skipped (--force); the guest may be busy")
        return True
    asked, busy = [], None
    for vmid in vmids or lt["vmids"]:
        ok, why, did = idle_probe(lt, vmid, lxc, log)
        if did:
            asked.append(vmid)
        if not ok:
            busy = (vmid, why)
            break
    if busy is None:
        if asked:
            log.line(f"{name}: idleCheck passed in {word} {', '.join(map(str, asked))}")
        return True
    vmid, why = busy
    force = config.hint("refresh_force", name=name)
    if by_name:
        log.line(f"{name}: not refreshed now: {word} {vmid} isn't idle ({why}); `{force}` refreshes it anyway")
        if isinstance(getattr(log, "busy", None), list):   # RunLog's: the CLI says so, and exits BUSY_EXIT
            log.busy.append((name, f"{word} {vmid} isn't idle ({why}); `{force}` refreshes it anyway"))
        return False
    most = ic.get("maxSkips", IDLE_MAX_SKIPS)
    skips, first = note_skip(name, now, log, rotation)
    log.line(f"{name}: not refreshed now: {word} {vmid} isn't idle ({why}); window {skips} of {most}, the next "
             "one tries again")
    if skips >= most:
        waits = (f"its swap onto the image it runs ({image}) still waits" if cur.get("image") == image
                 else f"it still runs {cur.get('image')}, not {image}")
        schedule.daily_warn(name, f"idle:{name}", now, f":warning: guest {name}: {word} {vmid} wasn't idle in "
                            f"{skips} refresh windows since {times.shown_time(first)} ({why}), so {waits}. It's "
                            f"never forced: each window tries again, and `{force}` refreshes it now", log)
    return False
