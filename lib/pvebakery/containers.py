"""pvebakery.containers: a same-identity container's refresh (its root filesystem swapped) and an
LXC launch template's first launch.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import re
import subprocess
import time

from pvebakery import (common, config, configdrift, guest, instance, launch, pve, recovery, secretprints, secretsrc,
                       times)


def refresh_ct(lt, name, image, disk, cur, state, now, log, forced=False, secrets_changed=False):
    """A same-identity container onto <image>: a new root filesystem made beside the running container (the image
    extracted, the host keys, sshd drop-in, secrets and files written in as its mapped root), the rollback the last
    refresh parked in unused0 freed once its journal is exported (only that one: anything else in an unusedN stops
    it), then stopped through HA, the new root filesystem swapped in with the old one as unused0, started,
    health-checked. A failure after the stop puts the old one back and starts it; one before it frees the new volume
    and changes nothing. Replication copies unused volumes too, so after an HA move the parked one is normally here as
    well, and is freed here like any other; replication then deletes its copy on the node the container left as
    stale. Only one that isn't here (HA moved it before a replication run) is left, its line replaced, and the
    summary names it. A stopped container (parked by a failed launch, or stopped by hand) is left alone. Its secrets
    and host keys are read before the marker (secretsrc.read_secrets, read_host_keys): one that can't be read changes
    nothing. Returns the summary, or None."""
    (vmid,) = lt["vmids"]
    g = guest.CtGuest(lt, vmid, log)
    g.node = launch.guest_node(vmid) or g.node
    if not g.ours():
        raise instance.BuildFailed("refresh", "tags", f"CT {vmid} isn't tagged {g.tags()}; not touching it")
    status = g.status()
    if status != "running":
        log.line(f"{name}: CT {vmid} is {status} (a launch that failed parks it; or stopped by hand): not refreshed "
                 f"onto {image}; start it or destroy it (root) first")
        return None
    if image not in pve.cached_files(g.node, "vztmpl"):
        raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:vztmpl on {g.node} yet")
    cfg = g.config()
    old = cfg["rootfs"].split(",", 1)[0]
    gib = int(max(disk, instance.disk_gib(cfg["rootfs"])))
    m = re.search(r",size=([^,]+)", cfg["rootfs"])
    size = m.group(1) if m else ""   # the old one's, as its line has it: a put-back writes that, not the new one's
    note = str(cfg.get("description", ""))
    m = guest.NOTE_IMAGE.search(note)
    was = m.group(1) if m else cur.get("image") or "unknown"   # what the old root filesystem runs, for its note
    m = guest.NOTE_ROLLBACK.search(note)
    # The note's rollback line, or guests.json's record of the swap that parked it when the note wasn't written after
    # (set_note is best effort).
    recorded = m.groups() if m else ct_rollback(cur, cfg)
    unused = {k: str(v).split(",", 1)[0] for k, v in cfg.items() if re.fullmatch(r"unused\d+", k)}
    stray = sorted(f"{k} {v}" for k, v in unused.items() if k != "unused0" or not recorded or v != recorded[0])
    # An unusedN naming a volume the container still uses (an mp1 path change that left its own volume as unusedN, if
    # Proxmox ever stops dropping that line) holds live data: say so, never "free it".
    used = {str(v).split(",", 1)[0]: k for k, v in cfg.items() if k == "rootfs" or re.fullmatch(r"mp\d+", k)}
    live = sorted(f"{k} {v} (also its {used[v]})" for k, v in unused.items()
                  if v in used and (k != "unused0" or not recorded or v != recorded[0]))   # a stray one; unused0: below
    if live:
        raise instance.BuildFailed("refresh", "unused", f"CT {vmid} has {', '.join(live)}: a volume it still uses, so nothing "
                          "freed or swapped. Never free it: remove only the unusedN line from the container's config "
                          "by hand (root), not with pct set --delete, which frees the volume")
    if stray:
        raise instance.BuildFailed("refresh", "unused", f"CT {vmid} has {', '.join(stray)}, which no refresh recorded (hand "
                          "work?): nothing freed or swapped. Free or keep it by hand (root); the next refresh goes on")
    parked = unused.get("unused0")
    for k, v in cfg.items():   # never free what the container still uses, whatever the note and unused0 say
        if parked and (k == "rootfs" or re.fullmatch(r"mp\d+", k)) and str(v).split(",", 1)[0] == parked:
            raise instance.BuildFailed("refresh", "unused", f"CT {vmid}'s unused0 {parked} is also its {k}: nothing freed or "
                              "swapped; fix the config by hand (root)")
    here = parked in g.volumes() if parked else False
    got = configdrift.swap_drift(lt, name, g, True, log, forced, secrets_changed)   # with the new root filesystem
    if got is None:   # forced, and the drift has gone since: nothing to do
        return None
    fields, before, drifted = got
    g.values = secretsrc.read_secrets(lt, log)   # before the marker and the new root filesystem
    left = recorded if parked and not here and recorded[1] != g.node else None   # moved before a replication run
    new = g.next_rootfs()
    launch.check_image(g.node, image)   # where it runs now, before the marker: a refusal changes nothing, as a VM's
    g.read_host_keys()   # likewise
    # Before anything is made, the swap's marker: a run cut off before it frees the new volume or puts the old root
    # filesystem back (SIGKILL after TimeoutStopSec, a node reboot) leaves it in guests.json, and the next run puts
    # the old one back, or frees the new volume, before anything else (resume_ct, as resume_swap for a VM). No
    # marker, nothing made.
    state[name] = dict(cur, swap={"rootfs": old, "new": new, "node": g.node, "gib": gib, "size": size, "image": image,
                                  "was": was, "at": times.stamp(now), **({"config": before} if fields else {})})
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:   # /etc/pve/priv read-only (no quorum)
        raise instance.BuildFailed("refresh", "state", f"CT {vmid} not refreshed: guests.json not writable "
                          f"({type(e).__name__}), so a swap cut off couldn't be found; it runs "
                          f"{cur.get('image') or was} as before") from None
    try:
        g.new_rootfs(new, gib)
        g.extract(image, new)
        g.push_identity(new)
        if here:
            # Its journal first. The image it ran is the pipeline's own record, guests.json's `previous` (the
            # note's rollback line names only volume and node, and the guest wrote nothing else we'd trust).
            prev = cur.get("previous") or {}
            launch.export_journal(g, parked, prev.get("image") if prev.get("disk") == parked else None,
                           "its old root filesystem was freed", log)
            # Only the volume: the swap's --unused0 replaces its line. Deleting the line on a running container could
            # stay pending, and apply at a later start to whatever unused0 names then.
            g.free(parked)
    except BaseException:   # a SIGTERM included: the container still runs as it was; the new volume goes
        try:
            g.free(new)
        except Exception as e:   # the marker stays: the next run frees it
            if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
                raise   # a systemd stop during this cleanup still ends the run
            log.line(f"{name}: couldn't delete {new}: {type(e).__name__}: {e}")
        else:
            clear_swap(name, cur, state, log)
        raise
    down = time.monotonic()
    try:
        g.stop()
        stopped_in = round(time.monotonic() - down)
        # The note's rollback line only once the check has passed
        g.swap(new, f"{gib}G", old, launch.image_note(image), fields)
        g.start()
        g.prepare()
    except BaseException as e:   # anything after the stop, a SIGTERM included: the old root filesystem back, up again
        with recovery.stop_deferred():   # a stop now waits until the put-back is done
            log.line(f"{name}: refresh failed ({e}); putting {old} back")
            try:
                g.swap_back(old, new, size, was, log, before)
            except instance.BuildFailed as r:   # the marker stays: the next run puts it back
                raise recovery.restore_failed(e, r) from None
            clear_swap(name, cur, state, log)
            raise
    downtime = round(time.monotonic() - down)
    # It passed its check: recorded first (the marker cleared), so nothing after this can make the next run put old
    # back or swap again (and free this rollback). Nothing between the check and this write calls Proxmox.
    state[name] = {"active": vmid, "image": image, "at": times.stamp(now),
                   "previous": {"vmid": vmid, "image": cur.get("image"), "disk": old, "node": g.node},
                   **secretprints.secret_record(lt, g.values, log)}
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        raise instance.BuildFailed("refresh", "state", f"CT {vmid} runs {image} and passed its check, but guests.json wasn't "
                          f"written ({type(e).__name__}): the next refresh puts {old} back and tries again") from None
    # Bookkeeping, best effort: a failure warns in the ✅ and the next run tries again (the up-to-date path).
    late = []
    for what, step in (("its rollback note", lambda: launch.set_note(g, image, (old, g.node))),
                       # unchanged for a running identity; a template that turned ha/replicate on gets them now
                       ("HA/replication", g.activate)):
        try:
            step()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                OSError) as e:
            log.line(f"{name}: {what} not done: {type(e).__name__}: {common.tail(str(getattr(e, 'stderr', None) or e), 1)}")
            late.append(f"{what} not done ({type(e).__name__})")
    return (f"{name} refreshed: CT {vmid} runs {image} (was {cur.get('image') or 'not recorded'}), {downtime} s down "
            f"({stopped_in} s of it the shutdown); {old} kept as unused0 for rollback"
            + (f"; {configdrift.drift_text(drifted)} applied" if fields else "")
            + (f"; {configdrift.UNREAD_FIELDS}" if forced and drifted is None else "")
            + (f"; {left[0]} (the rollback before) wasn't on {g.node} and is left on {left[1]}, where HA moved it "
               "from" if left else "") + (f"; {'; '.join(late)}: the next run tries again" if late else ""))


def ct_rollback(cur, cfg):
    """(volume, node) of the rollback root filesystem guests.json's `previous` records for a container, if its config's
    unused0 is still that volume, else None: the note's rollback line when the note wasn't written after a good
    swap. A put-back's unused0 is always a newer volume than `previous`, so never taken for it."""
    prev = cur.get("previous") or {}
    parked = str(cfg.get("unused0", "")).split(",", 1)[0]
    if prev.get("disk") and prev.get("node") and parked == prev["disk"]:
        return prev["disk"], prev["node"]
    return None


def clear_swap(name, cur, state, log):
    """The swap's marker out of guests.json (<cur>: the entry as it was before the marker). Not written, the next run
    finds the old root filesystem in place and running, and with the new volume kept as unused0 (a put-back that
    swapped it back) takes it as `kept`: resume_ct runs the launchHook again before its ❌, which is harmless (the hook
    makes its credentials again each time)."""
    if cur:
        state[name] = cur
    else:   # a container with no entry before (a parked launch started by hand): none after
        state.pop(name, None)
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:
        log.line(f"{name}: the swap's marker not cleared ({type(e).__name__})")


def is_lxc(tree, lt):
    return any(r["kind"] == "lxc" for r in tree["recipes"].get(lt["recipe"], {}).values())


def launch_ct(lt, name, image, disk, state, now, log, forced=False, secrets_changed=False):
    """An LXC launch template's first launch: the container made stopped from the image, its host keys, secrets and
    files written into its root filesystem, started, its data volume checked, the launch command and health check
    (pct exec on its node), then onboot, replication to every other node and HA. A container already there is never
    recreated: a same-identity one is refreshed (refresh_ct, the root-filesystem swap), any other left as it is. A
    launch that fails after the create leaves the container stopped, out of HA and not started at boot, data volume
    and all, for a look; the next run leaves it alone too. Its secrets are read before the create
    (secretsrc.read_secrets), and its host keys made or read (read_host_keys): one that can't be makes no container.
    Returns the summary, or None if nothing was done."""
    gs = [guest.CtGuest(lt, v, log) for v in lt["vmids"]]
    for g in gs:
        g.node = launch.guest_node(g.vmid) or g.node   # HA may have moved it
        if g.exists() and not g.ours():
            raise instance.BuildFailed("refresh", "tags", f"CT {g.vmid} isn't tagged {g.tags()}; not touching it")
    if any(g.exists() for g in gs):
        if lt["refresh"] != "same-identity":
            log.line(f"{name}: CT {', '.join(str(g.vmid) for g in gs if g.exists())} there and not on {image}; only "
                     "same-identity containers are refreshed, so it's left as it is")
            return None
        return refresh_ct(lt, name, image, disk, state.get(name) or {}, state, now, log, forced, secrets_changed)
    g = gs[0]
    g.values = secretsrc.read_secrets(lt, log)
    g.read_host_keys()
    try:
        g.create_from(image, disk)
    except instance.BuildFailed as e:
        if e.stage == "stopped":   # a stop, kept until the create had ended: most likely it's there
            raise instance.BuildFailed(e.stage, e.step, f"{e.detail}. CT {g.vmid}, if it's there, was made but never "
                                       "set up or started, and nothing launches it again until it's destroyed "
                                       "(root)") from None
        raise
    try:
        g.restore_etc(image)
        g.push_identity()
        g.start()
        g.prepare()
        g.activate()
    except BaseException as e:   # a SIGTERM included: never left running half-made, nor in HA
        with recovery.stop_deferred():   # a stop now waits until it is parked
            log.line(f"{name}: launch failed ({e}); CT {g.vmid} left stopped and out of HA")
            g.park()
            if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
                raise
            detail = e.detail if isinstance(e, instance.BuildFailed) else \
                f"{type(e).__name__}: {common.tail(str(getattr(e, 'stderr', None) or e), 3)}"
            raise instance.BuildFailed("refresh", "launch", f"{detail}. CT {g.vmid} is left stopped, out of HA and not "
                              "started at boot, with its data volume, for a look; nothing launches it again until "
                              "it's destroyed (root)") from None
    state[name] = {"active": g.vmid, "image": image, "at": times.stamp(now), "previous": None,
                   **secretprints.secret_record(lt, g.values, log)}
    return f"{name} created: CT {g.vmid} runs {image}"
