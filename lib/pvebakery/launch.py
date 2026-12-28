"""pvebakery.launch: launch templates' refreshes: refresh() of one guest (two-slots, same-identity),
template VMs, holds, and refresh_all() over every enabled template.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import time

from pvebakery import (common, config, configdrift, containers, distribution, guest, idlecheck, instance, pipeline,
                       pool, pve, recovery, resize, schedule, secretprints, secretsrc, times, twoslots)


def public_key(text, what):
    """`ssh-ed25519 <base64>` from one line of text (a .pub file, or what a guest sends back), checked: one line, an
    ed25519 key blob of the right length. Anything else raises BuildFailed naming `what`, never the text."""
    lines = [x for x in str(text).splitlines() if x.strip()]
    parts = lines[0].split() if len(lines) == 1 else []
    try:
        blob = base64.b64decode(parts[1], validate=True) if len(parts) >= 2 and parts[0] == "ssh-ed25519" else b""
    except ValueError:
        blob = b""
    if len(blob) != 51 or not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
        raise instance.BuildFailed("refresh", "key", f"{what} isn't one ed25519 public key")
    return f"ssh-ed25519 {parts[1]}"


def retire_failed(idle, image, active, e, serving=True):
    """What a failed retire leaves and how to finish it. retire() takes the old slot out of HA first, so after a
    late failure (the shutdown, onboot, replication) the ha_stop hint no longer applies: then it's root. Not
    <serving>: the old slot was already stopped."""
    left = "still be running" if serving else "start again, though it was already stopped"
    return (f"VM {idle} runs {image} and is active; retiring VM {active} failed ({type(e).__name__}), so it may "
            f"{left}. Stop it: `{config.hint('ha_stop', vmid=active)}` if it's still HA-managed, else as "
            f"root (break-glass), `qm shutdown {active}` on its node, and `qm set {active} --onboot 0`")


def image_note(image_file, rollback=None):
    """The guest's Proxmox description: which image it runs, for an audit of running guests on whichever node it's
    on, and for a same-identity container the rollback root filesystem (volume, node) its last refresh parked
    (NOTE_ROLLBACK). Host side, so the guest can't change it."""
    for ext in (".qcow2", distribution.LXC_EXT):
        if image_file.endswith(ext):
            image_file = image_file[:-len(ext)]
            break
    return (f"{guest.NOTE_PREFIX}-image: {image_file}"
            + (f"\n{guest.NOTE_PREFIX}-rollback: {rollback[0]} on {rollback[1]}" if rollback else ""))


def set_note(g, image_file, rollback=None):
    pve.pvesh("set", g.api("/config"), "--description", image_note(image_file, rollback))


def node_run(node, argv, timeout):
    """<argv> as root on cluster node <node>: here, or over the nodes' pinned root SSH. Returns the CompletedProcess."""
    if node != pve.here():
        argv = pve.node_ssh(node, f"root@{node}", shlex.join(argv))
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def import_root(g, image, fields):
    """A same-identity VM swap's new root disk: <image> imported as scsi0, with the config lines <fields>, in one call.
    Setting scsi0 again leaves the old disk attached as unusedN: the rollback. At instance.IMPORT_LIMIT the import is
    stopped whole on the VM's node (pve.pvesh_group), so the put-back finds the config unlocked; what it had written
    is in no config, so it's named, not deleted. A stop waits for the import's end (stop_deferred), and a Ctrl-C is
    ignored until then: either would kill only the timeout or the ssh here, and leave pvesh running with the lock. The
    volumes are listed after that wait, so a stop never waits for the listing (instance.SAME_PUT_BACK_WORST): its ❌
    only says that a half-made disk may be left."""
    past = f"{image}'s import into VM {g.vmid} on {g.node} stopped after {instance.IMPORT_LIMIT} s"
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)   # ignored in the ssh it starts too
    try:
        with recovery.stop_deferred():
            try:
                pve.pvesh_group(g.node, "set", g.api("/config"), "--scsi0",
                                f"{instance.DISK_STORAGE}:0,import-from={config.STORAGE}:import/{image},discard=on",
                                *configdrift.config_args(fields), limit=instance.IMPORT_LIMIT)
            except subprocess.TimeoutExpired:   # what a stop kept until here says too
                raise instance.BuildFailed("refresh", "import", f"{past}. A half-made disk may be left there, in no "
                                           "config") from None
    except instance.BuildFailed as failed:
        if failed.stage == "stopped":
            raise
        try:
            left = g.unreferenced()
            left = left and (f". {', '.join(left)} there is named for it but in no config, most likely the "
                             f"half-made disk: if nothing needs it, "
                             + ", ".join(f"`pvesm free {v}`" for v in left) + " (root)")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as e:
            left = f". A half-made disk may be left there (its volumes not listed: {type(e).__name__})"
        raise instance.BuildFailed("refresh", "import", past + (left or "")) from None
    finally:
        signal.signal(signal.SIGINT, before)


def export_journal(g, vol, image, what, log):
    """Before a refresh deletes <vol> (<what>: a two-slot guest destroyed, a same-identity guest's old root disk
    dropped, a same-identity container's parked root filesystem freed), its /var/log/journal is copied out on its node
    by the journal export hook (hooks.export_journal, given the volume, the guest and the image), typically from a
    snapshot's read-only clone without mounting it. <image>: what the disk ran, None if that isn't known. Best effort:
    a failure is posted once to alerts and the refresh goes on (the disk is deleted all the same)."""
    for ext in (".qcow2", distribution.LXC_EXT):
        if image and image.endswith(ext):
            image = image[:-len(ext)]
    image = image or f"unknown-{vol.split(':', 1)[-1]}"
    try:
        if not guest.JOURNAL_EXPORT:   # hooks.export_journal null: nothing to copy it out with
            return True
        fields = {"{vol}": vol, "{guest}": g.lt["name"], "{image}": image}
        argv = [re.sub(r"{(vol|guest|image)}", lambda m: fields[m.group(0)], a) for a in guest.JOURNAL_EXPORT]
        r = node_run(g.node, argv, guest.JOURNAL_WAIT)
        if r.returncode == 0:
            log.line(f"{g.name}: {r.stdout.strip()}")
            return True
        why = common.tail(r.stderr or r.stdout or f"exit {r.returncode}", 2)
    except (subprocess.TimeoutExpired, OSError) as e:
        why = f"{type(e).__name__}: {e}"
    why = " ".join(why.split())
    if len(why) > 300:   # the ⚠️ has the last 300 characters
        log.line(f"{g.name}: its journal's export failed: {why}")
    common.slack(f":warning: {g.lt['name']}: the journal of {g.word} {g.vmid}'s {vol} ({image}) on {g.node} wasn't exported "
          f"before {what}: {why[-300:]}. The refresh went ahead without it.", alert=True)
    return False


def prune_journals(node, log):
    """The lifecycle's part for exported journals on <node>: the old ones deleted by the hooks.prune_journals
    command. Never fails the node: logged, and the next distribute tries again."""
    if not guest.JOURNAL_PRUNE:   # hooks.prune_journals null
        return
    try:
        r = node_run(node, list(guest.JOURNAL_PRUNE), 60)
        log(f"lifecycle: {node}: " + (r.stdout.strip() if r.returncode == 0
                                      else f"journals not pruned: {common.tail(r.stderr or r.stdout, 1)}"))
    except (subprocess.TimeoutExpired, OSError) as e:
        log(f"lifecycle: {node}: journals not pruned ({type(e).__name__})")


def guest_node(vmid):
    """The node VM <vmid> is on now, from the cluster (HA may have moved it), or None if it's missing or its node is
    offline."""
    for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"):
        if int(g.get("vmid", 0)) == int(vmid):
            return None if g.get("status") == "unknown" else g.get("node")   # "unknown": its node is offline
    return None


def gone_from_cluster(vmid):
    """<vmid> isn't in the cluster at all, which guest_node's None doesn't tell apart from a guest whose node is
    offline. False when the cluster can't be asked: only a definite answer alerts."""
    try:
        guests = pve.pvesh_json("get", "/cluster/resources", "--type", "vm")
        return not any(int(g.get("vmid", 0)) == int(vmid) for g in guests)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return False


def reregister(g, log):
    """An up-to-date runner guest GitHub no longer knows (removed in Settings, say) is registered again. Any other
    answer leaves it alone; register.sh refuses while a job runs."""
    status = g.runner_status()
    if status == "absent":
        log.line(f"{g.name}: GitHub doesn't know the runner: registering it again")
        g.register_runner()
        g.wait_online()


def replaced_in_the_way(lt):
    """Why the guest a template `replaces` (an older guest it takes over from, with the same MAC, say) stops this one
    starting, or None: it must be stopped, and not under HA asking for it started (HA would start it again beside
    this one). A guest that's gone is no obstacle."""
    rp = lt.get("replaces")
    if not rp:
        return None
    kind, vmid = rp.split(":")
    for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"):
        if int(g.get("vmid", 0)) == int(vmid) and g.get("type") == ("lxc" if kind == "ct" else "qemu"):
            if g.get("status") != "stopped":
                return f"{rp} is {g.get('status')}: stop it through HA first (ha-manager set {rp} --state stopped)"
    for r in pve.pvesh_json("get", "/cluster/ha/resources"):
        if r.get("sid") == rp and r.get("state") == "started":
            return f"HA still wants {rp} started: ha-manager set {rp} --state stopped first"
    return None


def check_image(node, image):
    """BuildFailed (refresh, image check: it holds, as a planted or damaged file doesn't mend itself) unless <image> on
    <node> is the published file (distribution.verify_image)."""
    try:
        distribution.verify_image(node, image)
    except distribution.Unreadable as e:   # temporary (SSH, a timeout): retried at the next run, not held
        raise instance.BuildFailed("refresh", "image", str(e)) from None
    except RuntimeError as e:   # checked before anything is touched: whatever runs (if anything) runs on
        raise instance.BuildFailed("refresh", "image check", f"{e}. Nothing was changed.") from None


def target_image(tree, lt):
    """The image file a guest should run: the template's pin, else its recipe's newest build. None until
    there is one, or while the newest wasn't published (made while lifecycle.keep was 0, which pruned the older ones):
    the next build is due. While this node's manifests are behind for the recipe (distribution.manifests_behind:
    another runner built it since, so the newest build here isn't the newest, and a guest on the newer one would be
    refreshed down) it's the image the guest already runs (recorded_image), so only an image change waits
    (behind_line) and the rest of a refresh goes on: None if it has none yet, or while state.json can't be read. A pin
    names its image itself, so it's followed all the same."""
    if lt.get("pin"):
        return lt["pin"]
    manifests = distribution.newest_manifests(tree)
    behind = distribution.manifests_behind(manifests)
    if distribution.is_behind(behind, lt["recipe"]):
        return recorded_image(lt) if behind else None
    ms = manifests.get(lt["recipe"]) or []
    return ms[0]["file"] if ms and distribution.is_published(ms[0]) else None


def recorded_image(lt, node=None):
    """The image guests.json records for <lt>'s guest (a warm pool's workers; with <node>, a template's current VM
    there), or None: no row, an unreadable file, or an image of another recipe (the template was moved to this one
    since, so what it now asks for may not fit that image)."""
    try:
        row = common.load_json(guest.guests_path()).get(lt["name"]) or {}
        image = ((row.get("nodes") or {}).get(node) or {} if node else row).get("image")
    except (OSError, ValueError, AttributeError):
        return None
    k = distribution.image_key(image) if isinstance(image, str) else None
    return image if k and k[0] == lt["recipe"] else None


def behind_line(lt):
    """Why <lt>'s guests get no new image now, as the end of `refresh <name>: `, or None: this node's manifests are
    behind for its recipe, or state.json can't be read (then nothing of the guest is refreshed). None for a pinned
    template, whose image is known."""
    behind = {} if lt.get("pin") else distribution.manifests_behind()
    if not distribution.is_behind(behind, lt["recipe"]):
        return None
    return ("not refreshed to a newer image: " if behind else "not refreshed: ") + distribution.behind_text(
        behind, lt["recipe"] if behind else None)


def recipe_disk(tree, image_file, lt=None):
    """The guest's root disk: the size its build was made for, or the template's rootDiskGiB if that's bigger. The
    size is the build's manifest's, so a pin to a build whose recipe version file has since been deleted still has
    it; a build from before the manifest recorded it falls back to the recipe version file, and
    with that gone too it's a ❌ naming the build, not a KeyError."""
    k = distribution.image_key(image_file)
    m = next((m for m in distribution.newest_manifests(tree).get(k[0]) or [] if m.get("file") == image_file), {})
    gib = m.get("rootDiskGiB") or ((tree["recipes"].get(k[0]) or {}).get(".".join(map(str, k[1]))) or {}).get(
        "rootDiskGiB")
    if not gib:
        raise instance.BuildFailed("refresh", "disk", f"{image_file}: no root disk size: no manifest here records it (none, or "
                          f"one from before it was recorded) and recipes/{k[0]}/{'.'.join(map(str, k[1]))}.yml is "
                          "gone; pin a later build")
    return max(gib, (lt or {}).get("rootDiskGiB") or 0)


def first_creation_failed(e, what, stopped=None, kept=None):
    """The error to raise for a VM's creation that failed with no guest running: a first one, or a new slot made while
    the active slot, VM <stopped>, was already stopped. Step `create`, so refresh_one's ❌ doesn't say "the guest that
    ran before still runs" when none did, and it isn't held. A systemd stop is passed on as it is. <kept>: how the
    clean-up left it (clean_up)."""
    if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
        return e
    detail = f"{e.step}: {e.detail}" if isinstance(e, instance.BuildFailed) else \
        f"{type(e).__name__}: {common.tail(str(getattr(e, 'stderr', None) or e), 3)}"
    before = (f"VM {stopped}, the active slot, was already stopped and is left as it was" if stopped else
              "Nothing ran before it")
    if kept:
        return instance.BuildFailed("refresh", "create", f"{detail}. {before}: the half-made {what} {kept}")
    return instance.BuildFailed("refresh", "create", f"{detail}. {before}: the half-made {what} is removed, and "
                       "the next refresh makes it again")


def clean_up(g, name, cur, state, log, by_hand):
    """The clean-up of VM <g>, whose creation failed (Guest.discard): None once it's gone, else how it was left, as the
    ❌ says it, with the VM recorded as half-made (recovery.record_half_made). <by_hand>: the next refresh doesn't
    destroy it itself (a same-identity VM, or a slot given a new, blank data volume)."""
    try:
        why = g.discard() if g.exists() else None
        if not why:
            return None
        left = f"is stopped and kept: {why}" + (
            f" once you've also destroyed the half-made VM {g.vmid}, after the volume is copied or freed "
            f"(`qm destroy {g.vmid} --purge 1`)" if by_hand else "")
    except Exception as e:   # the next refresh retries, or refuses it; an active guest is untouched either way
        log.line(f"couldn't destroy VM {g.vmid}: {type(e).__name__}: {e}")
        left = f"may still be there, even running: cleaning it up failed ({type(e).__name__}, see the journal)" + (
            f". If it is, and it's tagged {g.tags()}, destroy it by hand (`qm destroy {g.vmid} --purge 1`), after "
            "copying or freeing any volume named for it that its config doesn't name (docs/tree.md)" if by_hand else "")
    if not recovery.record_half_made(g, name, cur, state, log):
        left += (f". guests.json couldn't be written, so it isn't recorded as half-made: destroy VM {g.vmid} before "
                 "the next refresh, which may take it for the guest")
    return left


def held_advice(lt, idle, src):
    """What to do with a volume two-slots template <lt>'s idle slot <idle> holds besides its root disk, by case:
    <src> is the slot holding the data volume as scsi1, if any. Never advice that attaches a volume to a VMID its name
    doesn't name (twoslots.NEVER_ATTACH)."""
    if not lt.get("dataVolume"):
        return ("the template has no dataVolume, so neither slot uses one: move it to another guest or remove it by "
                "hand (root)")
    if src is not None:
        return (f"VM {src} already holds the guest's data volume as scsi1, so this is another one (attaching it to "
                f"VM {src} as scsi1 would detach the guest's): move it to another guest or remove it by hand (root)")
    return ("no slot holds a data volume as scsi1: if this is the guest's data (root), reassign it to the slot that "
            f"should run it: `qm disk move {idle} <disk> --target-vmid <vmid> --target-disk scsi1` (Proxmox moves the "
            "config line and renames it to that slot's; never a second `qm set` line for a volume still attached), "
            f"then `{config.hint('refresh', name=lt['name'])}` takes that slot as the active one and hands the volume "
            f"over (this refusal holds the template); {twoslots.NEVER_ATTACH}. If it isn't the guest's data, remove "
            "it by hand (root)")


def refresh(tree, name, now, log, force=False, rotate=False, skip_idle=False):
    """Refresh guest <name> if it doesn't run its target image, or (<force>: asked for by name) if it does but its
    launch template's fields or its secrets have drifted (forced_drift), or (<rotate>: the scheduled run) if it does
    and its secretRotation is auto and a secret changed (secretprints.rotation_check, after the up-to-date pass's own
    work). A container asked for by name that differs in nothing but cores, memory or swap gets them while it runs
    (resize.resize_ct), with no swap; so does one the scheduled run (<rotate>) finds up to date
    (resize.resize_scheduled), unless its secrets are rotated: that swap applies them. Returns a one-line summary, or
    None if up to date or its idleCheck says the guest is busy (idlecheck.idle_gate; <skip_idle>: `refresh --force`,
    not asked). Raises BuildFailed (the guest that was running before still runs, or is put back) or another error.

    An `onDemand` guest (a same-identity VM kept off between uses) is made, swapped and started only by a refresh asked
    for by name (<force>), which always swaps it onto a fresh root disk, even on the image it runs, and starts it. A
    scheduled run or a build leaves it alone, stopped or running, new image or not: a running one is in use, and the
    next refresh by name takes the new image anyway. The up-to-date pass is skipped with it, so nothing here starts
    it.

    While this node's manifests are behind for its recipe, the image the guest runs is its target (target_image): the
    up-to-date pass runs, and so does a swap onto that same image (a secret rotation, drift applied by name, an
    onDemand guest's fresh disk) if this node has that image's manifest, whose sha512 it's checked against. Without
    it a rotation waits (rotation_waits), and a refresh by name fails with nothing changed."""
    lt = tree["launch-templates"][name]
    waits = behind_line(lt)
    if lt["refresh"] in ("warm-pool", "template"):
        if waits:
            log.line(f"refresh {name}: {waits}")
        return (pool.refresh_pool if lt["refresh"] == "warm-pool" else refresh_template)(tree, name, now, log)
    state = common.load_json(guest.guests_path())
    cur = state.get(name) or {}
    if cur.get("swap"):   # a same-identity swap that was cut off (SIGKILL, node reboot): put back first
        return (recovery.resume_ct if containers.is_lxc(tree, lt) else recovery.resume_swap)(lt, name, cur, state, log)
    if cur.get("handover"):   # a two-slots data volume handover that was cut off: the volume back first
        return twoslots.resume_handover(lt, name, cur, state, log)
    on_demand = bool(lt.get("onDemand"))
    if on_demand and not force:
        log.line(f"{name}: on demand: left alone by the scheduled run and builds (not made, swapped or started); "
                 f"`{config.hint('refresh', name=name)}` gives it a fresh guest")
        return None
    if waits:
        log.line(f"refresh {name}: {waits}")
    image = target_image(tree, lt)
    if not image:
        return None
    lxc = containers.is_lxc(tree, lt)
    # On demand (so asked for by name) and on its target image: swapped onto a fresh root disk of it, stopped or
    # running, drift or not; the swap applies the template's fields and reads the secrets as any swap does.
    fresh = on_demand and cur.get("image") == image
    if fresh:
        forced = ([], [])
    else:
        forced = (configdrift.forced_drift(lt, name, cur, lxc, log)
                  if force and cur.get("image") == image and lt["refresh"] in HOLD_KINDS else None)
    drift, secrets = forced or ([], [])
    resized = None
    sizes_due = False   # a container whose cores, memory or swap this scheduled run sets
    if lxc and resize.size_only(drift, secrets):   # set while it runs; then the up-to-date pass below, as on any run
        resized = resize.resize_ct(lt, name, cur, now, log)
        forced = None
    rotating = False   # a scheduled rotation: a swap onto the same image for secret drift alone
    if cur.get("image") == image and not forced:
        # Up to date, but the template's ha/replicate may have changed since the guest was made: activate() brings
        # the guest in line (adds what's missing, removes what it no longer asks for). Best effort: the guest is
        # looked for where it runs now (HA may have moved it), and a guest that can't be reached is left for the next
        # run without an alert, since nothing needs refreshing. So is one the cluster can't place (/cluster/resources
        # failing): nothing is touched, and gone_from_cluster isn't asked.
        active = cur.get("active")
        alive = False   # ours and running: only then is its secret rotation checked
        try:
            where = guest_node(active) if active else None
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as e:
            log.line(f"{name}: up to date; where it runs not read ({type(e).__name__}), so HA/replication and files "
                     "not checked; the next apply tries")
            return resized
        if where:
            g = (guest.CtGuest if lxc else guest.Guest)(lt, active, log)
            g.node = where
            try:
                if g.ours() and g.status() == "running":
                    alive = True
                    g.activate()
                    # A guest without the note gets it now, not at its next swap: an audit reads it to know the
                    # image.
                    cfg = g.config()
                    note = str(cfg.get("description", ""))
                    m = guest.NOTE_IMAGE.search(note)
                    # A container's note also carries its rollback line, which only a refresh writes: written now if
                    # guests.json records the swap that parked unused0 and the note doesn't (its note failed), else
                    # left alone.
                    rb = containers.ct_rollback(cur, cfg) if lxc and not guest.NOTE_ROLLBACK.search(note) else None
                    # Missing; or, for a VM, still the old image's (a swap whose note failed).
                    if not m or (not lxc and m.group(1) != image_note(image).split(": ", 1)[1]) or rb:
                        set_note(g, image, rb)
                        log.line(f"{name}: up to date; {image_note(image, rb)} written into its description")
                    # never raises but for a stop
                    sizes_due = configdrift.drift_warning(lt, name, g, lxc, image, now, log, scheduled=rotate)
                    if cur.get("drop") and not lxc:   # old root disks a swap couldn't delete
                        left = recovery.drop_recorded(g, name, state, log)
                        if left:
                            log.line(f"{name}: up to date; {', '.join(left)} not deleted yet; the next apply tries")
                    g.sync_files()
                    if lt.get("githubRunner"):
                        reregister(g, log)
            except instance.BuildFailed as e:   # sync_files: a file not written; reregister: the registration failed
                if e.stage == "stopped":   # systemd stopping the run: the run ends here
                    raise
                what = "runner not registered again" if e.step == "register" else "files not synced"
                log.line(f"{name}: up to date; {what} ({e.detail}); the next apply tries")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                    OSError) as e:
                log.line(f"{name}: up to date; HA/replication or files not checked ({type(e).__name__}); "
                         "the next apply tries")
            # Last, so a failure in it never skips the work above; never in a build's refreshes (no <rotate>).
            if rotate and alive and lt["refresh"] in HOLD_KINDS:
                secrets = secretprints.rotation_check(name, lt, cur, state, now, log) or []
                if secrets and waits and not distribution.published_sha512(image):
                    rotation_waits(name, image, secrets, now, log)
                    secrets = []
                rotating = bool(secrets)
        elif active and gone_from_cluster(active):
            # Not an offline node (that comes back): destroyed by hand or lost. Nothing makes it again on this image,
            # since a hand destroy is usually meant; the next image's refresh does.
            what = f"{'CT' if lxc else 'VM'} {active}"
            log.line(f"{name}: {what} recorded on {image} isn't in the cluster; not refreshed")
            schedule.daily_warn(name, f"gone:{name}", now, f":warning: guest {name}: {what}, on {image} in the pipeline's "
                       f"guests.json, isn't in the cluster. Nothing makes it again until the next image: if it "
                       f"should be there now, its row comes out of guests.json and the next refresh makes it; "
                       f"if not, a PR disables its launch template", log)
        if not rotating:
            if lt.get("idleCheck"):   # up to date: a count of busy windows it had ends (a rotation's: once it's gone)
                idlecheck.forget_idle(name, log, now)
            # Last too, and after the rotation check: a rotation's swap applies the sizes itself. A changed secret that
            # only gets a ⚠️ doesn't hold them up: setting them leaves the guest's secrets as they are. The idleCheck
            # isn't asked, as by name: nothing is interrupted.
            if sizes_due:
                resized = resize.resize_scheduled(lt, name, cur, now, log)
            return resized
        forced = (drift, secrets)   # the swap paths below: onto the same image, its secret drift applied
        if sizes_due:   # that swap applies them: if it fails, refresh_one says they still differ
            log.sizes_left = {*(getattr(log, "sizes_left", None) or ()), name}
    if waits and not distribution.published_sha512(image):   # by name: a swap onto the image it runs
        raise instance.BuildFailed("refresh", "image", f"{image}, the image it runs, has no manifest on {pve.here()}, "
                                   "so it can't be checked for the swap that would apply this; nothing changed: "
                                   f"{waits}")
    content = "vztmpl" if lxc else "import"
    if lt["node"] not in pve.online_nodes()[0]:   # an HA failover's own case: its cache can't be read, nothing made there
        raise instance.BuildFailed("refresh", "node", f"{lt['node']}, the template's node, is offline or not in the cluster; "
                          "nothing changed, and the next refresh tries again")
    if image not in pve.cached_files(lt["node"], content):
        raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:{content} on {lt['node']} yet")
    # Up front for two slots: a refused file costs no rollback slot, and the new slot is made on the template's node
    # (or beside a data volume HA has moved, whose node's copy is checked before the idle slot's destroy, below). A
    # same-identity VM's is checked where its copy is used: the template's node for a first creation, the node it runs
    # on now for a swap (HA may have moved it), so a bad copy on the template's node never holds a swap that doesn't
    # use it. A container's is checked before its marker.
    if not lxc and lt["refresh"] == "two-slots":
        check_image(lt["node"], image)
    disk = recipe_disk(tree, image, lt)
    # The guest that runs now asked whether it's idle (idleCheck) before anything about it changes: a busy one waits for
    # the next window, and nothing below runs. After the cheap refusals above, so a refresh that couldn't run anyway
    # isn't counted as a busy window.
    if not idlecheck.idle_gate(lt, name, cur, image, lxc, now, log, by_name=force, skip=skip_idle,
                               rotation=rotating):
        if sizes_due:   # the rotation's swap would have applied them: they don't wait for an idle guest
            (getattr(log, "rotations", None) or {}).pop(name, None)   # a failed resize isn't the rotation's failure
            return resize.resize_scheduled(lt, name, cur, now, log)
        if lxc and not force and not rotating:
            resize.size_waits(lt, name, cur.get("active"), image, now, log, busy=True)
        return None
    # Each path below reads the secrets (secretsrc.read_secrets) just before its first change to a guest (the idle
    # slot's destroy, a swap's marker, a create), and after any return that changes nothing: one that can't be read
    # fails with the guest that runs now untouched, and a guest left alone isn't failed for it.
    t0 = time.monotonic()
    written = False
    if lxc:
        summary = containers.launch_ct(lt, name, image, disk, state, now, log, bool(forced), bool(secrets))
        if not summary:
            return None
    elif lt["refresh"] == "two-slots":
        a, b = lt["vmids"]
        values = secretsrc.read_secrets(lt, log)   # before a slot is retired or destroyed
        # Each slot that exists is read, stopped and destroyed on the node it's on now (HA may have moved it); only
        # the new slot is made on the template's node.
        slots, present = {}, []
        for v in (a, b):
            sg = slots[v] = guest.Guest(lt, v, log)
            if not sg.exists():
                continue
            sg.node = guest_node(v)
            if not sg.node:   # in the cluster, but its node is offline: neither slot can be swapped safely
                raise instance.BuildFailed("refresh", "node", f"VM {v}'s node is offline; not touching either slot, the next "
                                  "refresh tries again")
            if not sg.ours():   # a slot's VMID taken by anything that isn't this template's guest: touch nothing
                raise instance.BuildFailed("refresh", "tags", f"VM {v} isn't tagged {sg.tags()}; not touching either slot")
            if sg.node != lt["node"]:
                log.line(f"{sg.name}: on {sg.node}, not the template's {lt['node']} (HA moved it); handled there")
            present.append(v)
        half = recovery.kept_half_made(cur, {v: slots[v] for v in present})   # never the active slot
        cur = recovery.with_half_made(cur, half)   # one destroyed or made again since isn't half-made any more
        # The active slot is the one running (the state file breaks a tie): never take a running slot as idle. With none
        # running, it's the recorded one: stopped by hand or by HA, it's the newest, and still has its onboot, HA and
        # replication until it's retired below.
        # With a data volume, the slot holding it is the active one, running or not (a handover that failed half-way
        # and couldn't put it back): it's never taken as idle, so never destroyed.
        running = [v for v in present if slots[v].status() == "running"]
        src = twoslots.data_holder(slots, present) if lt.get("dataVolume") else None
        whole = [v for v in running if v not in half]
        recorded = cur.get("active") if cur.get("active") in (whole or set(present) - set(half)) else None
        active = src or recorded or (whole[0] if whole else None)
        serving = active in running   # else nothing is cut off, handed a key back to or said to run
        idle = b if active == a else a
        # A stopped holder that isn't the recorded active slot, beside a volume its config doesn't name, or while the
        # recorded slot runs: most likely a new slot that failed with a new, blank data volume, and that Guest.discard
        # kept. Never taken as the active one: it would be kept as the rollback, and the other slot destroyed. Nor is
        # one recorded as half-made, whatever its volumes and whether it runs, until it's destroyed.
        unsure = src is not None and (src in half or src not in running and src != cur.get("active"))
        now_is = "running" if src in running else "stopped"
        try:
            left = slots[src].unreferenced() if unsure else []
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as e:
            if src not in half:
                raise instance.BuildFailed(
                    "refresh", "create", f"VM {src} is stopped with a data volume (scsi1), guests.json doesn't record "
                    "it as the active slot, and the volumes named for it couldn't be listed to tell whether it's a new "
                    f"slot whose creation failed ({type(e).__name__}). Nothing changed; the next refresh tries "
                    "again") from None
            log.line(f"{name}: the volumes named for VM {src} not listed ({type(e).__name__})")
            left = []   # refused below all the same
            first = ("The volumes named for it couldn't be listed: copy or free any its config doesn't name "
                     "(docs/tree.md) first. ")
        else:
            first = "Copy or free the volume its config doesn't name (docs/tree.md) first. " if left else ""
        beside = unsure and cur.get("active") in running
        if left or beside or src in half:   # `create`: the ❌ doesn't say what runs, and it isn't held
            why = [f"{', '.join(left)} on {slots[src].node} is named for it but isn't in its config"] if left else []
            if beside:
                why.append(f"VM {cur['active']}, the recorded one, runs without that volume")
            if src in half:
                why.append("it's recorded there as half-made")
            raise instance.BuildFailed(
                "refresh", "create", f"VM {src} is {now_is} with a data volume (scsi1), guests.json doesn't record it "
                f"as the active slot, and {', and '.join(why)}: most likely a new slot whose creation failed. Nothing "
                f"changed. {first}"
                f"If the VM is half-made, its scsi1 the new, blank one, destroy it with that (`qm destroy {src} "
                "--purge 1`), so the next refresh makes it whole. If its scsi1 is the guest's data, never destroy it: "
                + (f"`qm disk move {src} scsi1 --target-vmid {cur['active']} --target-disk scsi1` gives it to VM "
                   f"{cur['active']}" if beside else recovery.not_half_made(src, name) if src in half else
                   "the next refresh then takes it as the active slot"))
        # Recorded without its creation time: it may be another VM, restored there since. Never destroyed or stopped.
        unknown = next((v for v in present if v in half and half[v] is None), None)
        if unknown is not None:
            raise instance.BuildFailed(
                "refresh", "create", f"VM {unknown} is recorded as half-made without its creation time (it couldn't be "
                "read), so whether it's still that VM can't be told. Nothing changed. If it is, destroy it (`qm destroy "
                f"{unknown} --purge 1`), after copying or freeing any volume named for it that its config doesn't name "
                "(docs/tree.md), and the next refresh makes it again. If it's one you made or restored there since: "
                + (f"VM {active} is the active slot, so move what you need of it to another VMID first"
                   if active is not None else f"start it, then {recovery.not_half_made(unknown, name)}"))
        # Every refusal below before the first change (a stray running slot's retire, the idle slot's destroy), so
        # each one leaves both slots as they were.
        # The new slot is made beside the data volume it's to take over, on whichever node HA has moved it to: that
        # node's copy of the image is checked before the idle slot's destroy, so an image not there yet (or a bad
        # copy) costs no rollback slot.
        made_on = slots[src].node if src is not None else lt["node"]
        if made_on != lt["node"]:
            if image not in pve.cached_files(made_on, "import"):
                raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:import on "
                                           f"{made_on}, where VM {src} and its data volume are now, yet")
            check_image(made_on, image)
        cfg = slots[idle].config() if idle in present else None
        held = twoslots.data_disks(cfg) if cfg else []
        if held:   # never destroy a volume a slot holds besides its root disk, attached or left unusedN
            raise instance.BuildFailed("refresh", "data volume", f"VM {idle} holds {', '.join(held)} besides its root "
                                       f"disk; not destroying it, nothing changed: {held_advice(lt, idle, src)}")
        if idle in present:
            slots[idle].only_its_own()
        for v in running:
            if v != active:
                slots[v].retire()
        if idle in present:
            old = slots[idle]
            if cfg.get("scsi0"):   # a leftover whose import failed has none: nothing to export, destroyed as before
                m = guest.NOTE_IMAGE.search(str(cfg.get("description", "")))   # host-side: the image it was made from
                export_journal(old, cfg["scsi0"].split(",", 1)[0], m.group(1) if m else None, "its destroy", log)
            old.destroy()   # the slot's previous rollback copy, on whichever node it was
            half.pop(idle, None)
            cur = recovery.with_half_made(cur, half)
        g = guest.Guest(lt, idle, log)   # made on the template's node, or beside the data volume it's to take over
        g.values = values
        if made_on != g.node:
            log.line(f"{name}: the new slot is made on {made_on}, beside VM {src}'s data volume")
            g.node = made_on
        blank = False   # the new slot was given a new, blank data volume (or that was tried)
        try:   # the import and resize too: a half-made slot (a timed-out import, a SIGTERM) goes (Guest.discard)
            g.create_from(image, disk)
            if lt.get("dataVolume") and src is None:   # nothing to take over: a new, blank volume, as same-identity's
                blank = True
                pve.api_task(g.node, "set", g.api("/config"), "--scsi1",
                             f"{instance.DISK_STORAGE}:{lt['dataVolume']['sizeGiB']},discard=on")
            g.start()
            # With a volume to take over, only what the image and the launch make true without it (handover_data
            # does the rest), and not active (HA, replication) until it has the volume.
            g.prepare(data=src is None)
            if src is None:
                g.activate()
            # With a volume to take over, the slot that holds it is asked again whether it's idle: minutes have
            # passed since the gate above (the new slot's create, boot and baked check), and a session started in
            # them would be cut off when the handover stops it. Before the keys are read back, so a busy one
            # leaves nothing to put back. What's left of the gap: the key's handover with readBack (up to
            # guest.HANDOVER_WAIT) and the replica drop (up to guest.REPLICA_DROP_WAIT); seconds without either wait.
            busy = src is not None and not idlecheck.idle_gate(lt, name, cur, image, False, now, log, by_name=force,
                                                               skip=skip_idle, rotation=rotating, vmids=[src])
            # Last, once nothing else can fail: its keys back into SECRETS_DIR. A failure before this leaves the old
            # slot's key, and the old slot, in place.
            if not busy:
                log.read_back.extend(g.read_back())
        except Exception as e:
            with recovery.stop_deferred():   # a stop now waits until the cleanup is done
                kept = clean_up(g, name, cur, state, log, blank)   # blank: the only slot that holds a data volume
                # No slot ran before this one, nor does the stopped active one now (HA may have started it since)
                if active is None or (not serving and twoslots.known_stopped(slots[active])):
                    raise first_creation_failed(e, f"VM {idle}", active, kept) from None
                if kept and isinstance(e, instance.BuildFailed) and e.stage != "stopped":   # say so now: it may be held
                    e.detail += f". The new slot {kept}"
                raise
        if busy:   # as the gate above: nothing more now, the next window tries again; the new slot kept for a look
            try:
                g.retire()
            except instance.BuildFailed as e:
                if e.stage == "stopped":
                    raise
                log.line(f"{name}: VM {idle} not stopped ({e.detail}); the next refresh destroys it")
            except Exception as e:
                log.line(f"{name}: VM {idle} not stopped ({type(e).__name__}); the next refresh destroys it")
            return None
        # HA may have started a stopped active slot since: asked again (unreadable counts as running), as it's then
        # handed over from and retired like any running one.
        serving = serving or (active is not None and not twoslots.known_stopped(slots[active]))
        # A key read back with a slot running: the after-readback hook runs now so its readers take the new key, and
        # the old slot stopped only once the new one has used it. A handover that
        # fails puts the old key back and keeps the old slot active (BuildFailed, held). Not with the old slot already
        # stopped: the new one is the only one that can serve, so the hook runs at the run's end, as a first slot's.
        handed = twoslots.handover(lt, g, name, image, active, log) if serving and lt.get("readBack") else None
        # The row this refresh records, made before the handover so its marker can carry it: a run that finishes the
        # handover but can't record it (guests.json not writable, a SIGKILL) is then recorded by the next one.
        row = {"active": idle, "image": image, "at": times.stamp(now),
               "previous": {"vmid": active, "image": cur.get("image")} if active else None,
               **secretprints.secret_record(lt, values, log)}
        row = recovery.with_half_made(row, half)
        moved = (twoslots.handover_data(lt, g, slots[src], name, image, state, cur, now, log, row, serving)
                 if src is not None else None)
        if moved is not None:
            try:   # in HA and replicated now it has the volume (replication sends it in full once)
                g.activate()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                    OSError) as e:
                log.line(f"{name}: VM {idle} not in HA/replication yet ({type(e).__name__}); the next run tries")
        # The new slot is active from here (its key may already be read back): record it first, so a retire that
        # fails can't leave the state naming the old slot, and say exactly what happened.
        state[name] = row
        try:
            common.write_json(guest.guests_path(), state)
        except OSError as e:   # /etc/pve/priv read-only without quorum: say which slot really runs
            raise instance.BuildFailed("refresh", "state", f"VM {idle} runs {image} and is active, but guests.json still "
                              f"names the old slot ({type(e).__name__}: {e})"
                              + (f"; its data volume handover's marker stays, so the next run keeps VM {idle} if it "
                                 "still holds the volume and passes its health check, or else moves the volume back "
                                 f"to VM {src}" if moved is not None
                                 else f"; VM {active} wasn't retired and still runs" if serving
                                 else f"; VM {active} was already stopped but wasn't retired, so it may start again "
                                      "(HA, or at its node's boot)" if active else "")) from None
        if active:
            try:
                slots[active].retire()   # kept, stopped, not started at boot: the rollback, where it ran
            except instance.BuildFailed as e:
                if e.stage == "stopped":   # systemd stopping the run: not a retire failure, the run ends here
                    raise
                raise instance.BuildFailed("refresh", "retire",
                                           retire_failed(idle, image, active, e, serving)) from None
            except Exception as e:
                raise instance.BuildFailed("refresh", "retire",
                                           retire_failed(idle, image, active, e, serving)) from None
        summary = (f"{name} refreshed: VM {idle} runs {image}"
                   + (f"; VM {active} ({cur.get('image')}) " + ("stopped for rollback" if serving else
                      "was already stopped, kept for rollback") if active else "")
                   + (f"; data volume handed over from VM {src}, {moved} s down" if moved is not None
                      else ", no downtime" if serving or not active else "")
                   + (f"; handover: VM {idle}'s check passed {handed}, VM {active} stopped {twoslots.clock_hms()}"
                      if handed else "")
                   + (f"; {configdrift.drift_text(drift)} applied" if drift else ""))
    else:
        (vmid,) = lt["vmids"]
        g = guest.Guest(lt, vmid, log)
        why = replaced_in_the_way(lt)
        if why:
            raise instance.BuildFailed("refresh", "replaces", f"VM {vmid} not started: {why}")
        if not g.exists():
            check_image(g.node, image)   # the template's node, where it's made
            g.values = secretsrc.read_secrets(lt, log)   # before anything is made
            try:   # the import and resize too, so a timed-out import can't leave it without its data volume
                g.create_from(image, disk)
                if lt.get("dataVolume"):
                    pve.api_task(g.node, "set", g.api("/config"), "--scsi1",
                             f"{instance.DISK_STORAGE}:{lt['dataVolume']['sizeGiB']},discard=on")
                g.start()
                g.prepare()
                g.activate()
            except Exception as e:
                # A first creation that didn't finish is removed (there's nothing on it yet), so the next run
                # creates it whole instead of taking the swap path without a data volume.
                with recovery.stop_deferred():   # a stop now waits until the cleanup is done
                    kept = clean_up(g, name, cur, state, log, True)
                    raise first_creation_failed(e, f"VM {vmid}", kept=kept) from None
            state[name] = {"active": vmid, "image": image, "at": times.stamp(now), "previous": None,
                           **secretprints.secret_record(lt, g.values, log)}
            summary = f"{name} created: VM {vmid} runs {image}"
        else:
            # Swapped on the node it's on now (HA may have moved it), as refresh_ct does: every
            # node caches the image, and its replication jobs follow it.
            g.node = guest_node(vmid)
            if not g.node:   # in the cluster, but its node is offline
                raise instance.BuildFailed("refresh", "node", f"VM {vmid}'s node is offline; not touching it, the next refresh "
                                  "tries again")
            if not g.ours():
                raise instance.BuildFailed("refresh", "tags", f"VM {vmid} isn't tagged {g.tags()}; not touching it")
            half = recovery.kept_half_made(cur, {vmid: g})
            cur = recovery.with_half_made(cur, half)   # one made again since isn't half-made any more
            try:
                left = g.unreferenced() if half or not cur else []
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as e:
                if not half:
                    raise
                log.line(f"{name}: the volumes named for VM {vmid} not listed ({type(e).__name__})")
                left = []   # refused below all the same
            if left:   # most likely a first creation that failed and Guest.discard kept: never swapped as the guest
                raise instance.BuildFailed(   # `create`: the ❌ doesn't say a guest from before still runs
                    "refresh", "create", "guests.json " + (f"records VM {vmid} as half-made" if half else
                                                          f"doesn't record VM {vmid}") + f", and {', '.join(left)} on "
                    f"{g.node} is named for it but isn't in its config: most likely a first creation that failed. "
                    f"Nothing changed. Copy or free the volume (docs/tree.md), and if the VM is half-made destroy it "
                    f"(`qm destroy {vmid} --purge 1`), so the next refresh makes it whole"
                    + (f". If it holds the guest's data, never destroy it: {recovery.not_half_made(vmid, name)}"
                       if half else ""))
            if half:   # the volume gone, or in its config since: still not the guest
                raise instance.BuildFailed(
                    "refresh", "create", f"guests.json records VM {vmid} as half-made: its creation failed, and it was "
                    f"kept. Nothing changed. Destroy it (`qm destroy {vmid} --purge 1`), after copying or freeing "
                    "any volume named for it that its config doesn't name (docs/tree.md), so the next refresh makes it "
                    f"whole. If it holds the guest's data, never destroy it: {recovery.not_half_made(vmid, name)}")
            if g.node != lt["node"]:
                if image not in pve.cached_files(g.node, "import"):
                    raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:import on {g.node}, where "
                                      f"VM {vmid} is now, yet")
                log.line(f"{g.name}: on {g.node}, not the template's {lt['node']} (HA moved it); swapped there")
            # Where it runs now (HA may have moved it), before anything else here: a refusal comes ahead of a busy
            # runner, unreadable secrets, the marker and the stop.
            check_image(g.node, image)
            if lt.get("githubRunner") and g.status() == "running":
                # Never in the middle of a job: the next refresh run tries again. Not
                # knowing counts as busy. A job that starts between this and the shutdown is cut short (accepted).
                try:
                    status = g.runner_status()
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                    status = f"unknown ({type(e).__name__})"
                if status != "absent" and "busy=false" not in status:
                    log.line(f"{name}: not refreshed now, the runner is {status}; " + (
                        "its secret rotation is tried again at the next day's check" if rotating else
                        f"nothing retries a swap onto the same image by itself: `{config.hint('refresh', name=name)}` again "
                        "once it's idle" if forced else "the next refresh run tries again"))
                    return None
            old_disk = g.disk()
            # What's detached (unusedN) before the swap: of these, a swap that passes drops only the older root disks
            # guests.json recorded. With every other volume the config holds, they go into the marker: a resume
            # deletes none of them.
            cfg = g.config()
            had = sorted(recovery.unused_disks(cfg))
            # The template's cores, memory, network and name, set with the new disk (one call, so never one
            # without the other); what they were goes into the marker for a put-back.
            new_fields = configdrift.swap_drift(lt, name, g, False, log, bool(forced) and not fresh, bool(secrets))
            if new_fields is None:   # forced, and the drift has gone since: nothing to do
                return None
            fields, before, drifted = new_fields
            g.values = secretsrc.read_secrets(lt, log)   # before the marker and the stop
            # Before the stop, the swap's marker: a run cut off where nothing can put old_disk back (SIGKILL after
            # TimeoutStopSec, a node reboot) leaves it in guests.json, and the next run puts old_disk back before
            # anything else (resume_swap). No marker, no stop.
            state[name] = dict(cur, swap={"disk": old_disk, "image": image, "at": times.stamp(now),
                                       "unused": had, "disks": sorted(set(twoslots.data_disks(cfg))),
                                       **({"config": before} if fields else {})})
            try:
                common.write_json(guest.guests_path(), state)
            except OSError as e:   # /etc/pve/priv read-only (no quorum)
                raise instance.BuildFailed("refresh", "state", f"VM {vmid} not stopped: guests.json not writable "
                                  f"({type(e).__name__}), so a swap cut off couldn't be found; it runs "
                                  f"{cur.get('image')} as before") from None
            down = time.monotonic()
            try:
                g.stop()
                import_root(g, image, fields)
                g.follow()   # stopped, a failback could have moved it since the shutdown
                g.grow(disk)
                g.start()
                g.prepare()
            except BaseException as e:   # anything after the stop, a SIGTERM included: the old disk back, up again
                with recovery.stop_deferred():   # a stop now waits until the put-back is done
                    log.line(f"{name}: refresh failed ({e}); putting {old_disk} back")
                    recovery.put_back(g, old_disk, e, log, before)
                    state[name] = cur   # put back: the marker goes
                    try:
                        common.write_json(guest.guests_path(), state)
                    except OSError as e2:   # harmless: the next run finds old_disk in place and only says so
                        log.line(f"{name}: the swap's marker not cleared ({type(e2).__name__})")
                    raise
            downtime = round(time.monotonic() - down)
            # It passed its check: recorded first (the marker cleared), so nothing after this can make the next run
            # put old_disk back or swap again. The old root disks before old_disk are recorded too, until deleted:
            # only the ones guests.json already named, the last swap's rollback (previous.disk) and a drop still
            # pending. Any other detached volume (one detached by hand, a data volume, one guests.json lost track of)
            # is never deleted: it stays, and the ✅ names it.
            # Read before the stop: nothing between the check and this write calls Proxmox, so no failure here
            # can leave the marker on a swap that passed (the next run would undo it).
            prev = cur.get("previous") or {}
            # The disk that ran before old_disk: guests.json recorded its image. A drop still pending from an earlier
            # swap (Proxmox wouldn't delete it yet) keeps its image and export, so its journal isn't exported twice.
            pending = cur.get("drop") if isinstance(cur.get("drop"), dict) else {}
            drop = {vol: dict(pending.get(vol) or {"image": prev.get("image") if prev.get("disk") == vol else None,
                                                   "exported": False})
                    for vol in had if vol in pending or vol == prev.get("disk")}
            left = [vol for vol in had if vol not in drop]
            state[name] = {"active": vmid, "image": image, "at": times.stamp(now),
                           "previous": {"vmid": vmid, "image": cur.get("image"), "disk": old_disk},
                           **secretprints.secret_record(lt, g.values, log)}
            if drop:
                state[name]["drop"] = drop
            try:
                common.write_json(guest.guests_path(), state)
            except OSError as e:
                raise instance.BuildFailed("refresh", "state", f"VM {vmid} runs {image} and passed its check, but guests.json "
                                  f"wasn't written ({type(e).__name__}): the next refresh puts {old_disk} back "
                                  "and tries again") from None
            written = True
            # Bookkeeping, best effort: a failure warns in the ✅ and the next run tries again (the up-to-date path).
            late = []
            for what, step in (("its image note", lambda: set_note(g, image)),
                               # unchanged for a running identity; a template that turned ha/replicate on gets them
                               ("HA/replication", g.activate),
                               ("old root disks", lambda: recovery.dropped_all(recovery.drop_recorded(g, name, state, log)))):
                try:
                    step()
                except instance.BuildFailed as e:
                    if e.stage == "stopped":
                        raise
                    late.append(f"{what} not done ({e.detail})")
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError,
                        KeyError, OSError) as e:
                    log.line(f"{name}: {what} not done: {type(e).__name__}: {common.tail(str(getattr(e, 'stderr', None) or e), 1)}")
                    late.append(f"{what} not done ({type(e).__name__})")
            if left:
                log.line(f"{name}: {', '.join(left)} left detached on VM {vmid}: no refresh recorded "
                         f"{'it' if len(left) == 1 else 'them'} as an old root disk, so pvebakery never deletes "
                         f"{'it' if len(left) == 1 else 'them'}")
            summary = (f"{name} refreshed: VM {vmid} runs {image} "
                       + (f"on a fresh root disk (on demand), {downtime} s down" if fresh
                          else f"(was {cur.get('image')}), {downtime} s down")
                       + (f"; {configdrift.drift_text(drifted)} applied" if fields else "")
                       + (f"; {configdrift.UNREAD_FIELDS}" if forced and drifted is None else "")
                       + (f"; {'; '.join(late)}: the next run tries again" if late else "")
                       + (f"; {', '.join(left)} left detached (not an old root disk a refresh recorded: attach or "
                          "delete by hand)" if left else ""))
    if secrets:   # its own text, never in drift_text's three-field entries
        summary += f"; {secretprints.secret_drift_text(secrets)}: " + (
            "rotated (secretRotation auto)" if rotating else "applied")
        applied = getattr(log, "secrets_applied", None)
        if applied is None:
            applied = log.secrets_applied = {}
        applied[name] = sorted(n for n, _ in secrets)
    if rotating and isinstance(state.get(name), dict):   # read just now: the next check is a day on
        state[name]["secrets_checked"] = times.stamp(now)
        written = False
    if not written:
        common.write_json(guest.guests_path(), state)
    log.line(f"{name}: refresh took {round(time.monotonic() - t0)} s")   # the summary itself is the ✅ (refresh_one)
    return summary


def rotation_waits(name, image, secrets, now, log):
    """A due rotation of a guest whose image has no manifest on this node, whose manifests are behind: not tried (the
    image check would refuse it, and that would count as these values' failed rotation). A log line and a ⚠️ a day;
    the check asks again a day on."""
    (getattr(log, "rotations", None) or {}).pop(name, None)
    text = (f"{secretprints.secret_drift_text(secrets)}, not applied yet: {image}, the image it runs, has no manifest "
            f"on {pve.here()}, so it can't be checked for the swap")
    log.line(f"{name}: {text}; the next check (within a day) tries again")
    schedule.daily_warn(name, f"rotation-waits:{name}", now, f":warning: guest {name}: {text}. The next daily check "
                        "after the manifests are copied here applies it", log)


def remove_template(g, log):
    """Destroy template VM <g> if it's there: None once it's gone, else why not, while Proxmox refuses because a linked
    clone still uses its disk (`base volume … is still in use by linked cloned`; nothing is changed then); any other
    refusal raises BuildFailed, so it alerts. Not counted first, just tried: a clone made between a count and the
    destroy can't be lost, and the next refresh tries again. Only a VM tagged for this template; one that isn't a
    template yet is a creation that didn't finish (never started) and goes the same way, but one that's running is
    refused."""
    if not g.exists():
        return None
    if not g.ours():
        raise instance.BuildFailed("refresh", "tags", f"VM {g.vmid} isn't tagged {g.tags()}; not touching it")
    if str(g.config().get("template", "0")) != "1" and g.status() != "stopped":
        raise instance.BuildFailed("refresh", "template", f"VM {g.vmid} isn't a template and is {g.status()}; not touching it")
    g.only_its_own()
    try:
        pve.api_task(g.node, "delete", f"/nodes/{g.node}/qemu/{g.vmid}", "--purge", "1",
                 "--destroy-unreferenced-disks", "1")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        why = common.tail(str(getattr(e, "stderr", None) or e).strip(), 1)
        if "in use by linked clone" not in why:
            raise instance.BuildFailed("refresh", "template", f"VM {g.vmid} not destroyed: {why}") from None
        log.line(f"{g.name}: not destroyed yet ({why}); the next refresh tries again")
        return why
    log.line(f"{g.name}: destroyed")
    return None


def refresh_template(tree, name, now, log):
    """Template VMs, a pair on each node in `templates` (a linked clone needs its template on its own node's
    storage): when the target image changes, each node gets a
    new template in its VMID not in use, made from it as a guest is (never started, not at boot) and turned into a
    Proxmox template; guests.json's `nodes.<node>.active` names it, for the pool there to clone. The older one is
    destroyed once no linked clone uses it, tried again by every refresh; a new image while the older one is still in
    use waits for it (❌, the current template stays). A failure removes the half-made one; the current template is
    untouched either way. Each node on its own: one that's offline is left until it's back, and one that fails
    doesn't stop the others (the ❌ names it). While this node's manifests are behind for the recipe, each node's
    target is the image its current template was made from (recorded_image); one with none waits."""
    lt = tree["launch-templates"][name]
    image = target_image(tree, lt)
    behind = {} if image else distribution.manifests_behind()
    images = {row["node"]: image or (recorded_image(lt, row["node"]) if behind and lt["recipe"] in behind else None)
              for row in lt["templates"]}
    if not any(images.values()):
        return None
    _, down = pve.online_nodes()
    done, fails = [], []
    for row in lt["templates"]:
        node = row["node"]
        if not images[node]:
            continue
        if node in down:
            log.line(f"{name}: {node} is offline; its templates are left until it's back")
            continue
        try:
            part = refresh_template_node(tree, name, row, images[node], now, log)
        except instance.BuildFailed as e:
            if e.stage == "stopped":   # systemd stopping the run: no further nodes, and no message with these
                for x in fails + done:
                    log.line(f"{name}: {x}")
                raise
            # a refused image's "Nothing was changed." is this node's; the alert says the current template stays
            detail = e.detail.removesuffix(". Nothing was changed.") if e.step == "image check" else e.detail
            fails.append(f"{node}: {detail}")
            continue
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                OSError) as e:   # a Proxmox call that failed (an import, a resize, `template`): this node only
            detail = getattr(e, "stderr", None) or str(e)
            fails.append(f"{node}: {type(e).__name__}: {common.tail(str(detail), 2)}")
            earlier = common.before_tail(str(detail), 2)   # the ❌ has the last two lines
            if earlier:
                log.line(f"{name}: {node}: {type(e).__name__}, its earlier output: {earlier}")
            continue
        if part:
            done.append(part)
    if fails:
        raise instance.BuildFailed("refresh", "template", "; ".join(fails) + (f" (done: {'; '.join(done)})" if done else ""))
    if not done:
        return None
    return f"{name}: " + "; ".join(done)


def template_found(slots, image):
    """{active, image} of the pair's current template when guests.json doesn't name one that's there (its row was lost,
    or names one destroyed by hand), or None: of the finished templates in <slots> ({VMID: Guest}), the one whose
    note (host side) says it's from <image>, the target, else the one from the highest version and build.
    Destroying whichever VMID comes first could take the one the pool clones."""
    found = []
    for v, g in slots.items():
        cfg = g.config() if g.exists() else {}
        m = guest.NOTE_IMAGE.search(str(cfg.get("description", "")))
        file = f"{m.group(1)}.qcow2" if m else ""
        key = distribution.image_key(file)
        if key and str(cfg.get("template", "0")) == "1":
            found.append((file == image, key[1:], -v, file))
    if not found:
        return None
    _, _, v, file = max(found)
    return {"active": -v, "image": file}


def refresh_template_node(tree, name, row, image, now, log):
    """refresh_template for one node's pair; returns what it did (None if nothing), or raises BuildFailed."""
    lt = dict(tree["launch-templates"][name], node=row["node"], vmids=row["vmids"])
    node = row["node"]
    cur = ((common.load_json(guest.guests_path()).get(name) or {}).get("nodes") or {}).get(node) or {}

    def save(rec):
        st = common.load_json(guest.guests_path())
        st.setdefault(name, {}).setdefault("nodes", {})[node] = rec
        common.write_json(guest.guests_path(), st)

    slots = {v: guest.Guest(lt, v, log) for v in row["vmids"]}
    for v, g in slots.items():   # a VMID held by anything that isn't this template's: touch neither
        if g.exists() and (guest_node(v) != node or not g.ours()):
            raise instance.BuildFailed("refresh", "tags", f"VM {v} isn't a {g.tags()} VM on {node}; not touching {node}'s pair")
    active = cur.get("active") if cur.get("active") in slots and slots[cur["active"]].exists() else None
    if not active:
        found = template_found(slots, image)
        if found:
            cur = dict(found, at=times.stamp(now), previous=None)
            active = cur["active"]
            save(cur)
            log.line(f"{name}: guests.json named no template VM on {node} that's there; VM {active}, made from "
                     f"{cur['image']}, is taken as the current one")
    a, b = row["vmids"]
    older = (b if active == a else a) if active else None
    if active and cur.get("image") == image:
        if older and not slots[older].exists() and cur.get("previous"):   # gone some other way: forget it
            save(dict(cur, previous=None))
            return None
        if older and slots[older].exists() and remove_template(slots[older], log) is None:
            save(dict(cur, previous=None))
            return f"older template VM {older} on {node} destroyed, no clone uses it any more"
        return None
    if image not in pve.cached_files(node, "import"):
        raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:import on {node} yet")
    check_image(node, image)   # before the older template goes
    idle = older or next((v for v in (a, b) if not slots[v].exists()), a)
    why = remove_template(slots[idle], log)
    if why:
        raise instance.BuildFailed("refresh", "template", f"VM {idle}, the older template, isn't destroyed yet ({why}), so "
                          f"{image} waits for it; VM {active} stays {node}'s current template")
    t0 = time.monotonic()
    g = slots[idle]
    try:
        g.create_from(image, recipe_disk(tree, image, lt), onboot=False)
        pve.api_task(node, "create", f"/nodes/{node}/qemu/{idle}/template")
    except Exception:
        with recovery.stop_deferred():   # a stop now waits until the cleanup is done
            try:   # only ours: the VMID may have been taken by something else since remove_template looked
                if g.exists() and guest_node(idle) == node and g.ours():
                    g.only_its_own()   # else it's left, for remove_template to name at the next refresh
                    pve.api_task(node, "delete", f"/nodes/{node}/qemu/{idle}", "--purge", "1",
                             "--destroy-unreferenced-disks", "1", "--skiplock", "1")
            except Exception as e:   # the next refresh removes it (remove_template) before it makes one there
                log.line(f"couldn't destroy VM {idle}: {type(e).__name__}: {e}")
            raise
    rec = {"active": idle, "image": image, "at": times.stamp(now),
           "previous": {"vmid": active, "image": cur.get("image")} if active else None}
    save(rec)
    part = f"template VM {idle} on {node} made from {image}"
    if active:
        try:
            why = remove_template(slots[active], log)
        except instance.BuildFailed as e:   # the new template is made: say so; the next refresh tries again and alerts
            if e.stage == "stopped":
                raise
            part += f", {e.detail}; the next refresh tries again"
        else:
            if why is None:
                save(dict(rec, previous=None))
                part += f", VM {active} ({cur.get('image')}) destroyed"
            else:
                part += f", VM {active} ({cur.get('image')}) goes once no linked clone uses it"
    log.line(f"{name}: {node}'s template took {round(time.monotonic() - t0)} s")   # <part> itself is in the ✅
    return part


def refresh_all(tree, now, only=(), log_print=print, force=False, clock=None, rotate=False, skip_idle=False,
                busy=None):
    """Every enabled launch template (or the ones named), one after another. Returns the number of failures.
    A template with a refreshWindow (a quiet hour) is skipped outside it unless `force` (a refresh asked for by
    name), checked by `clock()` when the run reaches it (`now` without one). `rotate`: the scheduled run (`pvebakery
    refresh` with no names), which checks up-to-date guests' secrets (secretprints.rotation_check) and sets their
    containers' changed cores, memory and swap (resize.resize_scheduled); a build's refreshes never do either.
    `skip_idle`: `refresh --force` (by name), which doesn't ask a guest's idleCheck. Slack: ✅ per refresh, ❌ per
    failure (the old guest's state in the message), and one notice naming the guests whose fingerprints were
    baselined. <busy>: a list, given (name, why) for each guest asked for by name (`force`) that
    wasn't refreshed because its idleCheck said busy: not a failure, so cli.py exits BUSY_EXIT for it."""
    log = RunLog(log_print)
    distribution._VERIFIED.clear()   # each run checks each image afresh: a file can change between runs
    distribution.unbin_pins(tree, log.line)   # a pin to an image in the bin: back before any guest needs it
    behind = distribution.manifests_behind()
    gone = distribution.removed_recipes(tree, behind)   # no guest here is of these: distribute() says what they hold up
    if gone:
        behind = {rn: b for rn, b in behind.items() if rn not in gone}
    if behind != {}:   # no new image for these: a ⚠️ once a day here, a line from each one's refresh() (behind_line)
        left = [n for n, lt in sorted(tree["launch-templates"].items())
                if (n in only if only else lt["enabled"]) and not lt.get("pin")
                and (force or not lt.get("onDemand"))   # refresh() leaves an onDemand guest alone anyway, and says so
                and distribution.is_behind(behind, lt["recipe"])]
        distribution.behind_warning(behind, log.line, now, left)
    try:
        return refresh_each(tree, now, only, log, force, clock or (lambda: now), rotate, skip_idle)
    finally:
        if busy is not None:
            busy.extend(log.busy)
        if getattr(log, "baselined", None):
            common.slack(f":information_source: {secretprints.baseline_text(log.baselined)}", alert=False)
        secretsrc.report_sources(log, now)   # each secret source's line, and a ⚠️ for one that's down
        if log.read_back:
            twoslots.reapply(log)


# A swap that failed in the new guest itself: retried on every run, a same-identity guest would be stopped, swapped
# and put back each time. Anything else (a node offline, the image not cached yet, the
# cluster unreadable, the guest agent or GitHub slow, a runner on a job, a put-back that failed) is retried as before,
# and so is a first creation (step `create`: nothing runs, so nothing is stopped again). A two-slots handover that
# failed is held too, whatever the cause: its put-back's re-apply starts another refresh, which would make a new slot
# and apply again, round and round. So is an image file that isn't the published one (`image check`): a planted or
# damaged file doesn't mend itself, and it holds even a first creation (it's checked before anything is made). Only
# these two strategies hold (HOLD_KINDS): a template or warm pool that hits one is retried, and alerts, on every run.
HOLD_STEPS = ("health check", "data volume", "launch command", "launch hook", "handover", "image check")
HOLD_KINDS = ("two-slots", "same-identity")


def holds_path():
    """{name: {image, template, step, at}}: beside guests.json, not in it, so a hold never makes a guest's row
    (a parked container has none, and its absence means something)."""
    return os.path.join(os.path.dirname(guest.guests_path()), "holds.json")


def template_hash(lt):
    """The launch template and its launchHook's script: a PR that fixes either ends a hold. Secrets aren't in it (a
    secret put right needs a refresh asked for by name: hints.refresh)."""
    h = hashlib.sha256(json.dumps(lt, sort_keys=True, default=str).encode())
    if lt.get("launchHook"):
        try:
            with open(os.path.join(guest.hooks_dir(), f"{lt['launchHook']}.sh"), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"missing")
    return h.hexdigest()[:16]


def held(tree, name, lt):
    """<name>'s hold, or None: a failure in one of HOLD_STEPS is recorded (holds_path()) with its target image and its
    launch template's hash, and holds the refresh until either changes, or until it's asked for by name (hints.refresh,
    which refresh_each passes as force). Two-slots and same-identity guests only. A hold whose image
    guests.json already records (a refresh that worked, then clear_hold couldn't write) holds nothing: the up-to-date
    pass still runs, and no ⚠️ claims a failure."""
    if lt["refresh"] not in HOLD_KINDS:
        return None
    try:
        h = common.load_json(holds_path()).get(name)
    except (OSError, ValueError):   # unreadable: no hold, so the refresh is tried as before (fails open)
        return None
    if not (isinstance(h, dict) and h.get("image") and h.get("image") == target_image(tree, lt)
            and h.get("template") == template_hash(lt)):
        return None
    try:
        cur = common.load_json(guest.guests_path()).get(name)
    except (OSError, ValueError):   # can't tell: the hold stands
        cur = None
    if isinstance(cur, dict) and cur.get("image") == h["image"] and not cur.get("swap"):
        return None
    return h


def set_hold(tree, name, lt, step, now, log):
    """Records the hold (held()); True if written. A holds.json that can't be read is replaced (held() ignores it, so
    it holds nothing anyway); one that can't be written (no quorum) holds nothing: the next run tries again."""
    try:
        try:
            holds = common.load_json(holds_path())
        except ValueError:
            log.line(f"refresh {name}: holds.json unreadable; replaced")
            holds = {}
        holds[name] = {"image": target_image(tree, lt), "template": template_hash(lt), "step": step,
                       "at": times.stamp(now)}
        common.write_json(holds_path(), holds)
        return True
    except (OSError, ValueError) as e:
        log.line(f"refresh {name}: the hold not recorded ({type(e).__name__}); the next apply tries again")
        return False


def clear_hold(name, log):
    """A refresh that worked (or found nothing to do) ends its guest's hold, and its failed resize's
    (resize.size_hold). Best effort: a hold left behind only matters while its image and template stay the same, which
    held() and size_hold() check."""
    try:
        holds = common.load_json(holds_path())
        if [k for k in (name, resize.size_hold_key(name)) if holds.pop(k, None) is not None]:
            common.write_json(holds_path(), holds)
            log.line(f"refresh {name}: its hold ended")
    except (OSError, ValueError) as e:
        log.line(f"refresh {name}: its hold not cleared ({type(e).__name__})")


def hold_warning(name, h, now, log):
    log.line(f"refresh {name}: held since {times.shown_time(h.get('at'))} ({h.get('step')} failed on {h.get('image')}); "
             "not tried again")
    schedule.daily_warn(name, f"held:{name}", now, f":warning: guest {name}: its refresh to {h.get('image')} failed at "
               f"{h.get('step')} ({times.shown_time(h.get('at'))}) and is held: not tried again until the image or its "
               f"launch template changes. `{config.hint('refresh', name=name)}` tries it now", log)


def held_upkeep(tree, name, lt, now, log):
    """A held container's changed size, which waits for the held swap, reported (resize.size_waits). And a held
    two-slots template with a dataVolume: its active slot's missing replication jobs made again. A handover
    whose replica drop timed out (a target offline) sets the old slot's jobs up again at once, but a job still waiting
    for its removal then counts as there, so that target gets none once the removal finishes; and while the template is
    held, the up-to-date pass that would add it doesn't run. Nor does the one that would put the slot back in its
    `haRule`, if the put-back couldn't: that's tried here too. Best effort: a log line."""
    if containers.is_lxc(tree, lt):
        try:
            active = (common.load_json(guest.guests_path()).get(name) or {}).get("active")
        except (OSError, ValueError, AttributeError):
            return
        resize.size_waits(lt, name, active, target_image(tree, lt), now, log)
        return
    if lt["refresh"] != "two-slots" or not lt.get("dataVolume") or not lt.get("replicate"):
        return
    try:
        active = (common.load_json(guest.guests_path()).get(name) or {}).get("active")
        where = guest_node(active) if active else None
        if not where:
            return
        g = guest.Guest(lt, active, log)
        g.node = where
        if g.ours() and g.status() == "running":
            g.replicate(True)
            if lt.get("ha") and lt.get("haRule"):
                g.ha_rule()
    except instance.BuildFailed as e:
        if e.stage == "stopped":
            raise
        log.line(f"refresh {name}: held; VM {active}'s replication or HA rule not checked ({e.detail})")
    except Exception as e:
        log.line(f"refresh {name}: held; its active slot's replication or HA rule not checked ({type(e).__name__})")


def refresh_each(tree, now, only, log, force, clock, rotate=False, skip_idle=False):
    # Warm pools after every other guest: a pool follows its dispatcher's active slot and key, so it comes after a
    # refresh of the dispatcher in the same run.
    fails = 0
    waiting = []
    # A swap that was cut off is put back whatever the window or `enabled` say: the guest may be down or on an
    # untested disk until then (resume_swap; a container's resume_ct; a two-slots data volume's resume_handover).
    try:
        cut_off = {n for n, g in common.load_json(guest.guests_path()).items()
                   if isinstance(g, dict) and (g.get("swap") or g.get("handover"))}
    except (OSError, ValueError) as e:   # each guest's refresh() reads it again: its own ❌
        log.line(f"guests.json unreadable ({type(e).__name__}); no cut-off swap found")
        cut_off = set()
    for name, lt in sorted(tree["launch-templates"].items(), key=lambda x: (x[1]["refresh"] == "warm-pool", x[0])):
        if only and name not in only:
            continue
        if name in cut_off:
            fails += refresh_one(tree, name, lt, now, log)
            continue
        if not lt["enabled"] and name not in only:
            continue
        if lt.get("refreshWindow") and not force and not schedule.in_window(lt["refreshWindow"], clock()):
            waiting.append(name)
            continue
        h = None if force else held(tree, name, lt)
        if h:
            hold_warning(name, h, now, log)
            held_upkeep(tree, name, lt, now, log)
            continue
        fails += refresh_one(tree, name, lt, now, log, force, rotate, skip_idle)
    # A run that began before a window opened and is still going when it does: the scheduled run's start joined it
    # (the refresh unit, <unit_prefix>-refresh.service, already active), so the guests it skipped get their turn now
    # rather than tomorrow.
    for name in waiting:
        lt = tree["launch-templates"][name]
        at = clock()
        if schedule.in_window(lt["refreshWindow"], at):
            log.line(f"refresh {name}: its window {lt['refreshWindow']} opened during this run")
            h = held(tree, name, lt)
            if h:
                hold_warning(name, h, at, log)
                held_upkeep(tree, name, lt, at, log)
                continue
            fails += refresh_one(tree, name, lt, at, log, rotate=rotate)
        else:
            log.line(f"refresh {name}: outside its window {lt['refreshWindow']}; at the next one")
    return fails


def what_ran(tree, name, lt):
    """The last sentence, with its leading space, of a ❌ or ⚠️ for a refresh that left <name>'s guest as it was: that
    it still runs, that it's stopped (every guest of the template there is: a slot HA or an operator stopped before the
    refresh was refused), or "" with no guest of the template's there. Not known counts as running."""
    still = " The guest that ran before still runs."
    try:
        row = common.load_json(guest.guests_path()).get(name) or {}
        if lt["refresh"] not in HOLD_KINDS:   # a pool's workers or template VMs: by its record only
            return still if row else ""
        lxc = containers.is_lxc(tree, lt)
        on = {int(g.get("vmid", 0)): g for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm")}
        ours = []
        for v in lt["vmids"]:
            if v not in on:
                continue
            g = (guest.CtGuest if lxc else guest.Guest)(lt, v, None)
            g.node = on[v].get("node") or g.node
            if on[v].get("status") == "unknown":   # its node is offline: neither its tags nor its state can be read
                return still
            if not g.ours():
                continue
            if g.status() != "stopped":
                return still
            ours.append(v)
        if not ours:
            return ""
        active = row.get("active") if row.get("active") in ours else ours[0]
        return f" The guest that ran before, {'CT' if lxc else 'VM'} {active}, is stopped."
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError,
            AttributeError):
        return still


def rotation_left_size(name, lt, now, log):
    """A scheduled rotation's failure, once posted: a container's changed size that its swap would have applied (refresh
    put <name> in log.sizes_left, and drift_warning said nothing) gets a ⚠️ a day of its own if it still differs
    (resize.size_waits). Never raises but for a stop."""
    if name not in (getattr(log, "sizes_left", None) or ()):
        return
    try:
        active = (common.load_json(guest.guests_path()).get(name) or {}).get("active")
    except (OSError, ValueError, AttributeError) as e:
        log.line(f"{name}: its size not compared with its launch template's ({type(e).__name__})")
        return
    resize.size_waits(lt, name, active, None, now, log, rotation=True)


def refresh_one(tree, name, lt, now, log, force=False, rotate=False, skip_idle=False):
    """One launch template's refresh, its Slack and metrics. Returns 1 for a failure, else 0. A forced swap onto the
    image the guest already runs is never held: nothing tries it again by itself, and a hold
    would stop its up-to-date pass (files, HA, a runner's registration) until the next image. Nor is a scheduled
    rotation's (also onto the same image): one that fails in HOLD_STEPS records the digest of the values it tried
    instead (secretprints.set_rotation_hold), so the next check doesn't try them again. Nor is a failed resize's
    (e.size_held), which has a record of its own (resize.size_hold)."""
    try:
        same = force and (common.load_json(guest.guests_path()).get(name) or {}).get("image") == target_image(tree, lt)
    except (OSError, ValueError, AttributeError):
        same = False
    try:
        summary = refresh(tree, name, now, log, force, rotate, skip_idle)
    except secretsrc.SecretUnavailable as e:   # nothing changed: no ❌ and no hold, a ⚠️ a day; retried each run
        rotation = (getattr(log, "rotations", None) or {}).pop(name, None) is not None
        log.line(f"refresh {name}: not refreshed: {e.detail}")
        if not e.temporary:   # a source that's down is one ⚠️ for all its guests, at the run's end (report_sources)
            schedule.daily_warn(name, f"secret:{name}", now, f":warning: guest {name} not refreshed: {e.detail}."
                                + what_ran(tree, name, lt) + (
                " A secret rotation: tried again at the next day's check." if rotation else " Retried each run."),
                log)
        if rotation:
            rotation_left_size(name, lt, now, log)
        return 1
    except instance.BuildFailed as e:
        if e.stage == "stopped":   # systemd stopping the run: no further guests
            common.slack(f":x: guest refresh stopped at {name}: {e.detail}. Guests not reached keep their image.",
                  alert=True)
            e.posted = True
            raise
        digest = (getattr(log, "rotations", None) or {}).pop(name, None)
        rotation = digest is not None   # a rotation swap is onto the same image: never an image's hold
        # Never an onDemand guest's: only a refresh by name swaps it, and that ignores holds
        hold = (lt["refresh"] in HOLD_KINDS and e.step in HOLD_STEPS and not same and not rotation
                and e.size_held is None
                and not lt.get("onDemand") and set_hold(tree, name, lt, e.step, now, log))
        stuck = (rotation and e.step in HOLD_STEPS
                 and secretprints.set_rotation_hold(name, digest, target_image(tree, lt), e.step, now, log))
        common.slack(f":x: guest {name} not refreshed ({e.step}): {e.detail}" + (" (a secret rotation)" if rotation
                                                                                 else "") + (
              "" if e.step in ("retire", "state", "launch", "create", "restore", "resume", "image check",
                               "address")
              else ". The current template stays."
              if lt["refresh"] == "template" else "." + what_ran(tree, name, lt)) + (
              f" Held: not tried again on {target_image(tree, lt)} until it or the launch template changes "
              f"(`{config.hint('refresh', name=name)}` tries it now)." if hold else "") + (
              f" Not tried again with these values: changed values, a new image or "
              f"`{config.hint('refresh', name=name)}` try again." if stuck else "") + (
              f" The scheduled run doesn't try these sizes again until the launch template or the image changes "
              f"(`{config.hint('refresh', name=name)}` tries them now)." if e.size_held else ""),
              alert=True)
        if rotation:
            rotation_left_size(name, lt, now, log)
        return 1
    except Exception as e:   # anything else (a TypeError from an API shape) is this guest's ❌, never the run's
        rotation = (getattr(log, "rotations", None) or {}).pop(name, None) is not None
        detail = str(getattr(e, "stderr", None) or e)
        if common.before_tail(detail, 3):   # the ❌ has the last three lines
            log.line(f"refresh {name}: {type(e).__name__}, its earlier output: {common.before_tail(detail, 3)}")
        common.slack(f":x: guest {name} not refreshed: {type(e).__name__}: {common.tail(detail, 3)}", alert=True)
        if rotation:
            rotation_left_size(name, lt, now, log)
        return 1
    (getattr(log, "rotations", None) or {}).pop(name, None)
    if summary:   # it did something (a None may be a busy runner's, not a pass): a hold it had ends
        # but a scheduled resize says nothing about a failed rotation, or one that waits for an idle guest
        if name not in (getattr(log, "resized", None) or ()):
            clear_hold(name, log)
            if lt.get("idleCheck"):   # and so does its count of busy windows
                idlecheck.forget_idle(name, log)
        testing = secretsrc.file_sources_used(log, name)
        common.slack(f":white_check_mark: {summary}" + (
            f"; secrets from file source {', '.join(testing)}: testing only" if testing else ""), alert=False)
        applied = (getattr(log, "secrets_applied", None) or {}).pop(name, None)
        pipeline.metrics({"event": "refresh", "guest": name, "summary": summary, "at": times.stamp(now),
                          **({"secrets": applied} if applied else {})})
    return 0


class RunLog:
    """The Log interface for refreshes: lines to the journal only (a refresh has no run directory yet)."""

    def __init__(self, out=print):
        self.out = out
        self.read_back = []   # SECRETS_DIR files a refresh changed (refresh_all re-applies once for them)
        self.busy = []        # guests asked for by name that weren't refreshed: their idleCheck said busy

    def line(self, text):
        self.out(text)

    journal_line = line   # pipeline.Log's

    def step(self, name, out, err):
        pass
