"""pvebakery.recovery: a same-identity swap that failed or was cut short: the old disk put back, a
swap resumed from guests.json's marker, and the old disks a swap recorded dropped.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import contextlib
import re
import signal
import subprocess

from pvebakery import common, config, configdrift, containers, guest, instance, launch, pve, times


@contextlib.contextmanager
def stop_deferred():
    """A put-back, a build's or failed refresh's cleanup, or a new guest's create (instance.create_guest), that a
    systemd stop mustn't cut short: a SIGTERM during the block is kept, and once the block is done (or has failed) the
    handler from before it runs, so the stop ends the run there instead of being lost and the run going on to the next
    guest. That handler raises (pipeline.stopped): what the block was raising goes into the stop's detail, so the ❌ still
    says what the guest runs (a failure that would have held the image isn't recorded as a hold then: the next run
    tries it once more). Where a stop already came (SIGTERM is ignored since: the block is that stop's own put-back or
    cleanup) or no handler is set, SIGTERM is ignored for the block, and nothing is kept. Only this process is spared,
    so whatever unit runs a refresh or a build needs KillMode=mixed, as pvebakery's have (units.render): under
    systemd's default, control-group, a stop also signals the block's own ssh and pvesh calls, and the put-back fails
    (its marker makes the next run try again). A stop in the instant before the block begins still skips it: a
    put-back's marker covers that. A cleanup has none: the next refresh removes a half-made slot, template VM or
    worker, but takes a half-made same-identity VM, or a first slot with its new data volume, for the guest."""
    got = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: got.append((signum, frame)))
    if not callable(previous):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    failed = None
    try:
        yield
    except BaseException as e:
        failed = e
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
        if got and callable(previous):
            try:
                previous(*got[0])
            except instance.BuildFailed as s:
                if failed is None:
                    raise
                raise restore_failed(s, failed) from None


def restore_identity(g, old_disk, log, config=None):
    """A same-identity swap that failed: its old root disk as scsi0 again (if the new one got in) and the config
    lines the swap set back as they were (<config>, the marker's), running again. Errors here
    are logged, not raised over the original failure; the ❌ says what state it's in."""
    try:
        g.follow()   # wherever HA has it now (a failback during the swap)
        g.stop()
        cur = g.disk()
        if cur != old_disk:
            pve.api_task(g.node, "set", f"/nodes/{g.node}/qemu/{g.vmid}/config", "--scsi0", f"{old_disk},discard=on")
            drop_unused(g, lambda vol: vol == cur, log)   # only the failed one; earlier rollbacks stay
        if config:   # set with the new disk in one call; set back even if that call never ran (the same values)
            pve.api_task(g.node, "set", f"/nodes/{g.node}/qemu/{g.vmid}/config", *configdrift.config_args(config))
        g.start()
    except Exception as e:
        log.line(f"{g.name}: putting {old_disk} back failed too: {type(e).__name__}: {e}")
        raise instance.BuildFailed("refresh", "restore", f"{g.name} may be down: the new disk failed and putting "
                          f"{old_disk} back failed too ({type(e).__name__}); see the journal") from None


def creation_time(g):
    """When Proxmox made VM <g>: its config's `meta` ctime, or None without one."""
    m = re.search(r"(?:^|,)ctime=(\d+)", str(g.config().get("meta", "")))
    return m.group(1) if m else None


def half_made_in(row):
    """What guest row <row> records as half-made, {"<vmid>": creation time or None}; {} for anything else there."""
    half = row.get("half_made")
    return half if isinstance(half, dict) else {}


def kept_half_made(cur, guests):
    """{vmid: its creation time} of the VMs <guests> ({vmid: Guest}, all there) that guest row <cur> records as
    half-made: kept after their creation failed (record_half_made). Only the same VM counts, by its creation time: one
    made, or restored, under that VMID since is another. One recorded without a time counts whichever it is, so it's
    never destroyed by a refresh."""
    marks = half_made_in(cur)
    return {v: marks[str(v)] for v, g in guests.items()
            if str(v) in marks and marks[str(v)] in (None, creation_time(g))}


def with_half_made(row, half):
    """<row> with <half> ({vmid: creation time}) as all it records as half-made: no key when there's none."""
    row = {k: v for k, v in row.items() if k != "half_made"}
    return {**row, "half_made": {str(v): at for v, at in half.items()}} if half else row


def record_half_made(g, name, cur, state, log):
    """VM <g>, left there after its creation failed, recorded as half-made in <name>'s row (<cur>), so no refresh takes
    it as the guest before it's destroyed. A row that has it as the active VM means one destroyed before this one was
    made, by hand or as the idle slot: nothing of it is kept but other half-made VMs. True if written; if not
    (no quorum), a log line."""
    try:
        at = creation_time(g)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        at = None
    half = {**half_made_in(cur), str(g.vmid): at}
    row = with_half_made({} if cur.get("active") == g.vmid else cur, half)
    try:
        common.write_json(guest.guests_path(), {**state, name: row})
    except OSError as e:
        log.line(f"{name}: VM {g.vmid} not recorded as half-made ({type(e).__name__})")
        return False
    return True


def not_half_made(vmid, name):
    """How a VM recorded as half-made that holds the guest's data after all becomes the guest."""
    return (f"take \"{vmid}\" out of `half_made` in {name}'s row in {guest.guests_path()} (root), and the next "
            "refresh takes it as the guest")


def failure_text(e):
    """A failure in a few words: a BuildFailed's detail, else its type and last line."""
    return e.detail if isinstance(e, instance.BuildFailed) else \
        f"{type(e).__name__}: {common.tail(str(getattr(e, 'stderr', None) or e), 1)}"


def restore_failed(e, r):
    """What a same-identity swap's failure or stop <e> raises when its put-back failed too (<r>, step restore), or a
    stop kept during a put-back or a cleanup (stop_deferred) when that ends in <r>: a stop stays a stop, so the run
    still ends there, its detail naming <r>; any other failure becomes the put-back's, naming the first."""
    if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
        return instance.BuildFailed("stopped", e.step, f"{e.detail}. And {failure_text(r)}")
    first = failure_text(e)
    return instance.BuildFailed("refresh", "restore", f"{r.detail}. The refresh had failed first: {first}")


def put_back(g, old_disk, e, log, config=None):
    """A same-identity swap that failed or was stopped (<e>) after the stop: <old_disk> back and running
    (restore_identity), and a runner guest registered again. A put-back that fails too says both: a stop stays a stop,
    so the run still ends there, its detail naming the put-back's failure; any other failure
    becomes the put-back's, naming the first. Either way the swap's marker stays in guests.json for the next run."""
    try:
        restore_identity(g, old_disk, log, config)
    except instance.BuildFailed as r:
        raise restore_failed(e, r) from None
    if g.registered:   # the new disk's config.sh --replace voided the old disk's credentials
        try:
            g.register_runner()
            g.wait_online()
        except Exception as e2:   # logged; the original failure is what's raised
            log.line(f"{g.name}: registering {old_disk}'s runner again failed ({type(e2).__name__}); "
                     "remove the runner in GitHub and the next refresh registers it")


def keep_running(g, sw, old):
    """A resume that found the old root in place and running: HA, if the cut-off run had asked it to stop the guest,
    asked to run it (Guest.ha_keep_running). Returns what to add to the resume's message, or "". Raises BuildFailed
    (step resume), the marker kept, if HA's state can't be read or set: cleared, nothing would start the guest again
    once HA had stopped it."""
    try:
        return "; HA, still asked to stop it, was asked to keep it running" if g.ha_keep_running() else ""
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as e:
        raise instance.BuildFailed("refresh", "resume", f"{g.name}'s refresh onto {sw['image']} was cut off; it runs "
                          f"on {old}, but whether HA is stopping it wasn't read or put right ({type(e).__name__}): it may "
                          "go down. The next refresh tries again") from None


def resume_swap(lt, name, cur, state, log):
    """guests.json still holds a same-identity VM's swap marker: the run that wrote it was cut
    off before it finished or put the old disk back (SIGKILL once TimeoutStopSec ran out, a node reboot, a crash).
    Whatever it got to (not yet stopped, stopped, the new disk imported, started, even through its check: none of it
    was recorded), the marker's disk goes back as scsi0, the swap's new one is deleted (never a volume the marker lists
    as in the VM's config before the swap, attached or detached) and the VM runs again; a VM still
    running on that disk is left as it is, except that HA is asked to keep it running if it was still asked to stop it
    (keep_running). Never taken as up to date, never swapped again in this run: always raises
    BuildFailed, so the ❌ says what was found; the next refresh (an onDemand guest's: only a refresh by name) tries
    the image again. A put-back that fails keeps the marker, so the run after tries again."""
    sw = cur["swap"]
    old = sw["disk"]
    (vmid,) = lt["vmids"]
    g = guest.Guest(lt, vmid, log)
    g.node = launch.guest_node(vmid)
    if not g.node:
        raise instance.BuildFailed("refresh", "resume", f"VM {vmid}'s refresh onto {sw['image']} was cut off, and its node is "
                          f"offline or it isn't in the cluster: {old} not put back yet; the next refresh tries")
    if not g.ours():
        raise instance.BuildFailed("refresh", "resume", f"VM {vmid}'s refresh onto {sw['image']} was cut off, but it isn't "
                          f"tagged {g.tags()} now: not touching it. {old} isn't put back: check it by hand (root); "
                          "the marker in guests.json stays until a run puts it back")
    found, status = g.disk(), g.status()
    log.line(f"{name}: a refresh onto {sw['image']} ({times.shown_time(sw['at'])}) was cut off; VM {vmid} is {status} "
             f"on {found}")
    with stop_deferred():   # a stop now waits until the put-back is done
        ha = ""
        if found != old or status != "running":   # the swap's config went in with its disk: back with old
            restore_identity(g, old, log, sw.get("config"))
        else:
            ha = keep_running(g, sw, old)
        # Any other new disk (a put-back killed between its scsi0 and its delete, an import that finished late):
        # only a volume the VM's config didn't hold before the swap goes. The marker's `disks` lists every volume it
        # held then, attached or detached, so a data volume detached since the cut-off stays. Known limit: a volume
        # that first came into the config after the marker was written (attached or rescanned by hand, then left
        # unusedN) can't be told from the swap's new disk, and is deleted with it.
        # A marker without `disks` (an earlier release's): which detached volume is the swap's can't be told, so
        # none is deleted; the ones it didn't list are named in the journal.
        if "disks" in sw:
            keep = set(sw["disks"]) | set(sw.get("unused") or ()) | {old}
            try:
                drop_unused(g, lambda vol: vol not in keep, log)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, OSError) as e:
                log.line(f"{name}: a new disk not deleted ({type(e).__name__}); delete it by hand (root)")
        else:
            try:
                extra = sorted(set(unused_disks(g.config())) - set(sw.get("unused") or ()) - {old})
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as e:
                log.line(f"{name}: VM {vmid}'s detached disks not read ({type(e).__name__}); none deleted")
                extra = []
            if extra:
                log.line(f"{name}: {', '.join(extra)} left detached on VM {vmid}: the cut-off swap's marker doesn't "
                         "say which is its new disk, if any, so none is deleted: check each and delete the swap's by "
                         "hand (root)")
        # The new disk may have replaced the runner's registration (config.sh --replace), even when it's no longer
        # in: a put-back killed between its scsi0 and its own registration leaves found == old. So with
        # the old disk found, it's registered again unless GitHub sees it online.
        if lt.get("githubRunner"):
            try:
                again = found != old or not g.runner_status().startswith("online")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                log.line(f"{name}: GitHub's view of {old}'s runner not read ({type(e).__name__}): not registered "
                         f"again. If GitHub shows it offline, run `{config.hint('refresh', name=name)}`: the up-to-date pass "
                         "registers it only once GitHub reports it absent")
                again = False
            try:
                if again:
                    g.register_runner()
                    g.wait_online()
            except Exception as e:
                log.line(f"{name}: registering {old}'s runner again failed ({type(e).__name__}); the next refresh "
                         "registers it")
        state[name] = {k: v for k, v in cur.items() if k != "swap"}
        try:
            common.write_json(guest.guests_path(), state)
        except OSError as e:   # harmless: the next run finds old in place, running, and only says so again
            log.line(f"{name}: the swap's marker not cleared ({type(e).__name__})")
        what = (f"the new disk {found} was in, so {old} is back and {found} deleted" if found != old else
                f"{old} was still in place" + (ha if status == "running" else f" ({status}): started again"))
        raise instance.BuildFailed("refresh", "resume", f"a refresh of VM {vmid} onto {sw['image']} "
                          f"({times.shown_time(sw['at'])}) was cut off (killed, or its node went down): {what}. "
                          f"VM {vmid} runs {cur.get('image')} again; " + (
                          "the next refresh tries the new image again" if sw["image"] != cur.get("image")
                          and not lt.get("onDemand") else   # onDemand: only a refresh by name swaps it
                          f"`{config.hint('refresh', name=name)}` tries the new image again"
                          if sw["image"] != cur.get("image") else
                          f"nothing tries a swap onto the same image by itself: `{config.hint('refresh', name=name)}` "
                          "again"))


def resume_ct(lt, name, cur, state, log):
    """guests.json still holds a same-identity container's swap marker (as resume_swap for a VM):
    the run that wrote it was cut off before it finished, freed the new volume or put the old root filesystem back
    (SIGKILL once TimeoutStopSec ran out, a node reboot, a crash). Whatever it got to (the new volume made or not,
    stopped, swapped, started, even through its check: none of it was recorded), the marker's root filesystem runs
    again: a new one swapped in is swapped back and kept as the recorded unused0 (as a failed check's, so the next
    refresh frees it after its journal), one never swapped in is freed, a stopped container is started, a running one
    that HA was still asked to stop is kept running (keep_running), and the
    launch hook runs again if the new one may have run it. Never taken as up to date, never swapped again in this run:
    always raises BuildFailed, so the ❌ says what was found; the next refresh tries the image again. A put-back that
    fails keeps the marker, so the run after tries again."""
    sw = cur["swap"]
    old, new = sw["rootfs"], sw["new"]
    (vmid,) = lt["vmids"]
    g = guest.CtGuest(lt, vmid, log)
    g.node = launch.guest_node(vmid)
    if not g.node:
        raise instance.BuildFailed("refresh", "resume", f"CT {vmid}'s refresh onto {sw['image']} was cut off, and its node is "
                          f"offline or it isn't in the cluster: {old} not put back yet; the next refresh tries")
    if not g.ours():
        raise instance.BuildFailed("refresh", "resume", f"CT {vmid}'s refresh onto {sw['image']} was cut off, but it isn't "
                          f"tagged {g.tags()} now: not touching it. {old} isn't put back: check it by hand (root); "
                          "the marker in guests.json stays until a run puts it back")
    cfg = g.config()
    found, status = str(cfg["rootfs"]).split(",", 1)[0], g.status()
    log.line(f"{name}: a refresh onto {sw['image']} ({times.shown_time(sw['at'])}) was cut off; CT {vmid} is {status} "
             f"on {found}")
    if found not in (old, new):
        raise instance.BuildFailed("refresh", "resume", f"CT {vmid}'s refresh onto {sw['image']} was cut off, and its rootfs is "
                          f"{found}, neither {old} nor {new}: not touching it; check it by hand (root). The marker "
                          "in guests.json stays until a run puts it back")
    # unused0 the new one: a put-back that swapped back and was cut off before its start (its note records it)
    kept = found == old and new in {str(v).split(",", 1)[0] for v in cfg.values()}
    hook = bool(lt.get("launchHook")) and (found == new or kept)   # the new one may have replaced its credentials
    with stop_deferred():   # a stop now waits until the put-back is done
        if found == new:
            g.hooked = hook
            try:   # stopped, swapped back (its config too, if the swap set some), started, the hook again
                # No `size` in a marker of v0.16.0 or earlier: the new one's, as that release put it back
                g.swap_back(old, new, sw.get("size", f"{sw['gib']}G"), sw["was"], log, sw.get("config"))
            except instance.BuildFailed as r:
                raise instance.BuildFailed("refresh", "resume", f"a refresh of CT {vmid} onto {sw['image']} "
                                  f"({times.shown_time(sw['at'])}) was cut off with {new} in, and putting {old} back failed: "
                                  f"{r.detail}. The next refresh tries again") from None
            what = f"the new root filesystem {new} was in, so {old} is back and {new} kept as unused0"
        else:
            ha = keep_running(g, sw, old) if status == "running" else ""
            freed = ""
            if not kept and sw["node"] != g.node:   # HA moved it before anything was swapped: the volume is there
                freed = f"; {new} (never swapped in) may be left on {sw['node']}: free it by hand (root)"
            elif not kept:
                try:
                    g.free(new)
                except (instance.BuildFailed, subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                    log.line(f"{name}: {new} not deleted ({type(e).__name__}); delete it by hand (root)")
                    freed = f"; {new} (never swapped in) not deleted ({type(e).__name__}): free it by hand (root)"
            if status != "running":
                try:
                    if sw.get("config"):   # as swap_back's: the values it had, set again before its start
                        try:
                            pve.api_task(g.node, "set", g.api("/config"), *configdrift.config_args(sw["config"]))
                        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                            log.line(f"{name}: its config lines not set again ({type(e).__name__}): starting it anyway")
                    g.start()
                except Exception as e:
                    log.line(f"{name}: starting it on {old} failed: {type(e).__name__}: {e}")
                    raise instance.BuildFailed("refresh", "resume", f"a refresh of CT {vmid} onto {sw['image']} "
                                      f"({times.shown_time(sw['at'])}) was cut off with it {status} on {old}, and "
                                      f"starting it failed ({type(e).__name__}): it may be down. The next refresh "
                                      "tries again") from None
            if hook:
                try:
                    g.launch_hook()
                except Exception as e:   # logged; what was found is what's raised
                    log.line(f"{name}: {old} runs again, but its launch hook failed ({type(e).__name__}); the next "
                             "refresh runs it again")
            what = (f"{old} was still in place" + (ha if status == "running" else f" ({status}): started again")
                    + (f", {new} kept as unused0" if kept else "") + freed)
        containers.clear_swap(name, {k: v for k, v in cur.items() if k != "swap"}, state, log)
        raise instance.BuildFailed("refresh", "resume", f"a refresh of CT {vmid} onto {sw['image']} "
                          f"({times.shown_time(sw['at'])}) was cut off (killed, or its node went down): {what}. "
                          f"CT {vmid} runs "
                          f"{cur.get('image') or sw['was']} again; " + (
                          "the next refresh tries the new image again" if sw["image"] != cur.get("image") else
                          "nothing tries a swap onto the same image by itself: "
                          f"`{config.hint('refresh', name=name)}` again"))


def drop_recorded(g, name, state, log):
    """The old root disks a same-identity swap recorded in guests.json's `drop` ({volume: {image: what it ran, or
    None; exported: its journal copied out}}), each deleted after its journal is exported (once: a retry doesn't
    export or warn again). One Proxmox won't delete yet (an audit's read-only clone of it is still there, say)
    stays recorded, and the next run's up-to-date path tries again. One no longer attached is
    forgotten. Writes the record when it changed (an OSError is the caller's); returns the volumes left."""
    want = {vol: dict(d) for vol, d in (state[name].get("drop") or {}).items()}
    attached = unused_disks(g.config())
    tried = []
    for vol, d in sorted(want.items()):
        k = attached.get(vol)
        if not k:
            continue
        if not d.get("exported"):
            launch.export_journal(g, vol, d.get("image"), "its old root disk was dropped", log)
            d["exported"] = True   # tried: a failed export warned once, and the disk goes all the same
        try:
            pve.api_task(g.node, "set", g.api("/config"), "--delete", k)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, OSError) as e:
            log.line(f"{g.name}: old disk {vol} not deleted: {type(e).__name__}: "
                     f"{common.tail(str(getattr(e, 'stderr', None) or e), 1)}")
        tried.append(vol)
    still = unused_disks(g.config()) if tried else attached   # still attached, whatever the calls said
    left = {vol: d for vol, d in want.items() if vol in still}
    for vol in tried:
        if vol not in still:
            log.line(f"{g.name}: old disk {vol} deleted")
    if left != (state[name].get("drop") or {}):
        if left:
            state[name]["drop"] = left
        else:
            state[name].pop("drop", None)
        common.write_json(guest.guests_path(), state)
    return sorted(left)


def dropped_all(left):
    if left:
        raise RuntimeError(f"{', '.join(left)} still attached, kept for the next run")


def unused_disks(cfg):
    """{volume: unusedN key} of a VM config's detached disks."""
    return {str(v).split(",", 1)[0]: k for k, v in cfg.items() if re.fullmatch(r"unused\d+", k)}


def drop_unused(g, delete, log, before=None):
    """Same-identity: delete the unused (detached) disks <delete>(volume) picks, each after <before>(volume) if
    given (the journal export); deleting an unusedN entry deletes the volume. Only ever called on a VM tagged ours."""
    cfg = g.config()
    for k, v in sorted(cfg.items()):
        if re.fullmatch(r"unused\d+", k):
            vol = str(v).split(",", 1)[0]
            if delete(vol):
                if before:
                    before(vol)
                pve.api_task(g.node, "set", f"/nodes/{g.node}/qemu/{g.vmid}/config", "--delete", k)
                log.line(f"{g.name}: old disk {vol} deleted")
