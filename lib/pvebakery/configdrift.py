"""pvebakery.configdrift: a guest's config against its launch template's (net0, mount points,
resources): what a same-identity swap carries over, and the drift warnings.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import re
import subprocess

from pvebakery import config, guest, instance, launch, pve, resize, schedule, secretprints, secretsrc, times


def net_settings(line):
    """A net0 or ipconfig0 line as {key: value}; a VM's `<model>=<MAC>` (virtio=, e1000e=, any model) and a CT's
    hwaddr both as `mac`: whichever setting's value is a MAC. Settings without a value are dropped."""
    out = {}
    for part in str(line or "").split(","):
        k, sep, v = part.partition("=")
        if not sep:
            continue
        out["mac" if re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", v) else k] = v
    return out


def template_drift(lt, g, cfg, lxc):
    """[(field, guest's, template's)] for the launch template fields that reach a running guest only when it's made
    again: vmids (the guest's VMID no longer one of them), cores, memoryMiB, cpuUnits and a CT's swapMiB (each only when
    the template sets one; no line is Proxmox's 100 and 512), the network's bridge, VLAN, MAC (only when the template
    sets one), address and gateway, a VM's name (<guestName>-<vmid>), and a CT's data volume's mount path and, only
    when the template sets it, whether backups include it (dataVolume.mountPoint and .backup against mp1's mp= and
    backup=, when mp1 is there; the volume itself never changes). Read from the
    guest's running config <cfg>: a VM's net0 and ipconfig0, a CT's net0 and mp1. A CT's hostname isn't compared: a
    refresh never changes it, and a fresh launch takes the template's hostname. Settings the template doesn't make (a
    CT's firewall=1, type=veth) aren't either. A CT without a cores line has every host core: none."""
    n = lt["network"]
    if g.vmid not in lt["vmids"]:   # g.net() can't pick its slot's MAC; the VMID is the drift that matters
        return [("vmids", g.vmid, lt["vmids"])]
    have, want = net_settings(cfg.get("net0")), net_settings(g.net())
    ip_have = have if lxc else net_settings(cfg.get("ipconfig0"))
    ip_want = want if lxc else net_settings(g.ipconfig())
    cores = int(cfg["cores"]) if "cores" in cfg else (None if lxc else 1)
    rows = [("cores", cores, lt["cores"]),
            ("memoryMiB", int(cfg.get("memory", 512)), lt["memoryMiB"]),
            ("network.bridge", have.get("bridge"), n["bridge"]),
            ("network.vlan", int(have["tag"]) if have.get("tag") else None, n["vlan"]),
            ("network.address", ip_have.get("ip"), ip_want.get("ip")),
            ("network.gateway", ip_have.get("gw"), ip_want.get("gw"))]
    if lxc and "swapMiB" in lt:
        rows.insert(2, ("swapMiB", int(cfg.get("swap", 512)), lt["swapMiB"]))
    if "cpuUnits" in lt:
        rows.insert(2, ("cpuUnits", resize.cpu_units(cfg.get("cpuunits")), lt["cpuUnits"]))
    if want.get("mac"):
        rows.append(("network.mac", (have.get("mac") or "").upper() or None, want["mac"].upper()))
    if not lxc:
        rows.append(("name", cfg.get("name"), g.name))
    if lxc and lt.get("dataVolume") and cfg.get("mp1"):
        mp1 = mp_settings(cfg["mp1"])
        have = mp1.get("mp")
        rows.append(("dataVolume.mountPoint", have.rstrip("/") or "/" if have else have, lt["dataVolume"]["mountPoint"]))
        if "backup" in lt["dataVolume"]:   # no backup= on the line: Proxmox leaves the volume out
            on = mp1.get("backup", "0").lower() in ("1", "on", "yes", "true")
            rows.append(("dataVolume.backup", "true" if on else "false",
                         "true" if lt["dataVolume"]["backup"] else "false"))
    return [r for r in rows if r[1] != r[2]]


def mp_settings(line):
    """A CT's mpN line as {key: value}, its volume (the first part, which has no key) left out."""
    return dict(part.partition("=")[::2] for part in str(line or "").split(",")[1:] if "=" in part)


def mp_with(line, key, value):
    """The CT's mpN <line> with only its <key>= set to <value>: the same volume and every other setting as it was
    (mp: a service's state directory that moves with a new image; backup: whether backups include the volume)."""
    parts, setting = str(line).split(","), f"{key}={value}"
    rest = [setting if p.partition("=")[0] == key else p for p in parts[1:]]
    return ",".join([parts[0]] + (rest if setting in rest else [setting] + rest))


def drift_text(drift):
    return ", ".join(f"{f} {'none' if a is None else a} → {'none' if b is None else b}" for f, a, b in drift)


MAC_RE = r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"


def merged_net0(g, line, lxc):
    """The guest's net0 <line> with the template's bridge, VLAN, MAC (when it names one; a VM keeps its NIC model)
    and, for a container, ip and gw; every other setting it had (firewall=1, mtu, queues, type=veth, name=eth0) as
    it was."""
    want = net_settings(g.net())
    parts, seen = [], set()
    for part in str(line or "").split(","):
        k, sep, v = part.partition("=")
        key = "mac" if sep and re.fullmatch(MAC_RE, v) else k
        if key not in ("bridge", "tag", "mac", "ip", "gw"):
            parts.append(part)
            continue
        seen.add(key)
        if key == "mac" and not want.get("mac"):   # the template names none: the one it has stays
            parts.append(part)
        elif want.get(key) is not None:
            parts.append(f"{k}={want[key]}")
    for key in ("bridge", "mac", "tag", "ip", "gw"):
        if key not in seen and want.get(key) is not None:
            if key == "mac" and not lxc:   # a VM's MAC is its model's value, first
                parts.insert(0, f"virtio={want[key]}")
            else:
                parts.append(f"{'hwaddr' if key == 'mac' else key}={want[key]}")
    return ",".join(parts)


def drift_config(lt, g, cfg, lxc):
    """(new, old, drift) for a same-identity swap: the config lines that give the guest its
    launch template's fields (template_drift), set with the new root disk while it's stopped, and what they were
    (None: no such line, deleted again on a put-back). Nothing when nothing differs, or when its VMID left `vmids`
    (no swap can apply that)."""
    drift = template_drift(lt, g, cfg, lxc)
    fields = {f for f, _, _ in drift}
    if not fields or "vmids" in fields:
        return {}, {}, []
    net, ip = {"network.bridge", "network.vlan", "network.mac"}, {"network.address", "network.gateway"}
    new = {}
    if "cores" in fields:
        new["cores"] = str(lt["cores"])
    if "memoryMiB" in fields:
        new["memory"] = str(lt["memoryMiB"])
    if "swapMiB" in fields:
        new["swap"] = str(lt["swapMiB"])
    if "cpuUnits" in fields:
        new["cpuunits"] = str(lt["cpuUnits"])
    if fields & (net | ip if lxc else net):
        new["net0"] = merged_net0(g, cfg.get("net0"), lxc)
    if not lxc and fields & ip:
        new["ipconfig0"] = g.ipconfig()
    if "name" in fields:
        new["name"] = g.name
    # The data volume's mount path, set with the new root filesystem so the image and the path its services keep
    # their state in change together; put back with the old root filesystem. What Proxmox does with it (from
    # pve-container's src/PVE/LXC/Config.pm, and seen on a live refresh, which left only the swap's unused0): on a
    # stopped container the whole `set` is queued as pending, applied key by key and written once under the config lock
    # (any option that fails raises before the write, so nothing changes); an mpN naming an existing volid is taken as
    # it is (rescanned for its size, nothing allocated); the old line's volume is offered as an unusedN
    # (apply_pending_mountpoint), but write_pct_config drops an unusedN whose volume a mount point still uses, so the
    # same volume under a new path leaves no unused line. The swap's own --unused0 is the only one, as before. If that
    # ever changed, the extra unusedN would stop the next refresh before it changed anything (refresh_ct's stray check).
    # And should a call ever apply some lines and not the root filesystem, swap_back and resume_ct set the old lines
    # again before the old root filesystem starts.
    if "dataVolume.mountPoint" in fields:
        new["mp1"] = mp_with(cfg["mp1"], "mp", lt["dataVolume"]["mountPoint"])
    # Its backup= goes in the same way, not set while the container runs: only newer versions of pve-container apply
    # that to a running one, and the others leave it pending until its next start.
    if "dataVolume.backup" in fields:
        new["mp1"] = mp_with(new.get("mp1", cfg["mp1"]), "backup", int(lt["dataVolume"]["backup"]))
    return new, {k: cfg.get(k) for k in new}, drift


def config_args(values):
    """pvesh set arguments for {key: value}; a None deletes that line (it wasn't there before)."""
    gone = [k for k, v in values.items() if v is None]
    return ([a for k, v in values.items() if v is not None for a in (f"--{k}", str(v))]
            + (["--delete", ",".join(gone)] if gone else []))


# A forced swap's summary when swap_drift couldn't read the config again: any template drift forced_drift found is
# not applied, only the secrets
UNREAD_FIELDS = "template drift not checked nor applied (the config couldn't be read again before the swap)"


def swap_drift(lt, name, g, lxc, log, forced, secrets_changed=False):
    """drift_config() on the running guest's config (current=1) just before its swap. A config it can't read or make
    sense of applies nothing: a new image's swap goes on as before (the up-to-date check warns again), but a forced
    one onto the same image (<forced>) would change nothing, so it fails before the stop. So does a container with a
    data volume: its mount path may be what has to change with the image, and swapping without it only stops the guest for a put-back (the hook or check refuses), so it
    fails before the stop and runs as before. A forced one whose drift has gone since forced_drift read it (fixed by
    hand) returns None: nothing to apply, no swap. With <secrets_changed> (a forced one for secret drift, which the swap
    applies whatever the config says) neither: the swap goes on with whatever fields it could read, or none; a
    container with a data volume whose config can't be read still fails before the stop. A config it couldn't read
    returns ({}, {}, None): the summary of a forced swap then says its fields weren't applied (UNREAD_FIELDS)."""
    try:
        new = drift_config(lt, g, pve.pvesh_json("get", g.api("/config"), "--current", "1"), lxc)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError, TypeError,
            AttributeError) as e:
        log.line(f"{name}: template drift not read before the swap ({type(e).__name__}); its fields not applied")
        if forced and not secrets_changed:
            raise instance.BuildFailed("refresh", "drift", f"{g.word} {g.vmid}'s template drift couldn't be read again before "
                              "the swap, so a swap onto the same image would apply nothing: not stopped, it runs as "
                              "before") from None
        if lxc and lt.get("dataVolume"):
            raise instance.BuildFailed("refresh", "drift", f"CT {g.vmid}'s config couldn't be read before the swap, so its "
                              "data volume's mount path couldn't be checked against the template: not stopped, it "
                              "runs as before") from None
        return {}, {}, None
    if forced and not new[0] and not secrets_changed:
        log.line(f"{name}: up to date; the template drift has gone since it was read (fixed by hand?): nothing to "
                 "apply, not swapped")
        return None
    return new


def forced_drift(lt, name, cur, lxc, log):
    """A refresh asked for by name (hints.refresh, force) of a guest already on its target image: (template drift,
    secret drift) that make it swap onto the same image to apply them, or None (nothing differs, or it can't tell: the
    up-to-date path runs then, as on any apply). The secrets are read here, once the guest is known to be ours and
    running: one that can't be read raises (secretsrc.read_secrets), before anything changed. A row with no fingerprint
    record, or one made with another key, counts as changed, so the guest swaps once (decision 2). A container that
    differs only in cores, memory, swap or CPU weight isn't swapped but resized (resize.size_only), which needs to know
    that no secret changed: there a secret, or the fingerprint key, that can't be read fails this refresh."""
    active = cur.get("active")
    try:
        where = launch.guest_node(active) if active else None
        if not where:
            return None
        g = (guest.CtGuest if lxc else guest.Guest)(lt, active, log)
        g.node = where
        if not g.ours() or g.status() != "running":
            return None
        drift = template_drift(lt, g, pve.pvesh_json("get", g.api("/config"), "--current", "1"), lxc)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError, TypeError,
            AttributeError) as e:
        log.line(f"{name}: up to date; template drift not read ({type(e).__name__}), so not swapped")
        return None
    if drift and drift[0][0] == "vmids":
        log.line(f"{name}: {g.word} {active} is no longer in the template's vmids: a refresh can't apply that; "
                 "not swapped")
        return None
    secrets, values, read = [], {}, True
    try:
        values = secretsrc.read_secrets(lt, log)
    except instance.BuildFailed as e:   # the swap reads them again, and fails there if it swaps at all
        if e.stage == "stopped" or (lxc and resize.size_only(drift)):
            raise
        log.line(f"{name}: secrets not read ({e.detail}): secret drift not checked")
        read = False   # never "every secret removed"
    # None of its own: a template whose secrets were all removed needs no key, only its record's names
    key = secretprints.fingerprint_key(make=bool(values))
    if values and key is None:   # never a swap for it: no record could be written after, so it would swap each time
        if lxc and resize.size_only(drift):   # nothing says whether a secret changed too, which needs a swap
            raise instance.BuildFailed("refresh", "secrets", f"{drift_text(drift)} not applied: the secret fingerprint "
                                       "key can't be read or made, so whether a secret changed can't be told; nothing "
                                       "changed")
        log.line(f"{name}: the secret fingerprint key can't be read or made: secret drift not checked")
    elif read and (values or isinstance(cur.get("secrets"), dict)):
        secrets = secretprints.secret_drift(lt, cur, values, key)
        changed = {n for n, _ in secrets}
        if values:
            log.line(f"{name}: secrets " + ", ".join(f"{n} {'changed' if n in changed else 'unchanged'}"
                                                     for n in sorted(values)))
    if not drift and not secrets:
        log.line(f"{name}: up to date; no template drift" + (" and no secret changed" if values else "")
                 + ", nothing to apply")
        return None
    what = "; ".join(x for x in (drift_text(drift), secretprints.secret_drift_text(secrets)) if x)
    how = "set while it runs" if lxc and resize.size_only(drift, secrets) else \
        "swapped onto the same image to apply them"
    log.line(f"{name}: up to date, but {what}: {how} (asked for by name)")
    return drift, secrets


def small_disk_warning(lt, name, g, cfg, lxc, now, log):
    """A log line every run and a ⚠️ a day while an up-to-date guest's root disk is smaller than its template's
    rootDiskGiB (raised since the guest was made). Only that: it isn't template_drift, so no refresh by name swaps or
    resizes a guest for it. A bigger one (the recipe's, or grown by hand) is as it should be. Never raises."""
    want, have = lt.get("rootDiskGiB") or 0, instance.disk_gib(str(cfg.get("rootfs" if lxc else "scsi0")))
    if not 0 < have < want:   # 0: no size on the line, so not known
        return
    text = f"{g.word} {g.vmid}'s root disk is {have:g} GiB, smaller than its launch template's rootDiskGiB ({want})"
    log.line(f"{name}: up to date; {text}")
    schedule.daily_warn(name, f"disk:{name}", now, f":warning: guest {name}: {text}. Its next image's refresh makes a "
                        "root disk of that size; a refresh by name doesn't change it, unless it swaps the guest for "
                        "another reason", log)


def drift_warning(lt, name, g, lxc, image, now, log, scheduled=False):
    """The up-to-date path's check: a log line every run and a ⚠️ once a day per guest while a running guest's config
    differs from its launch template in a field only a new guest gets (a template change, or one by hand). Nothing is
    changed here. The config is read with current=1: what the guest runs with, not a change by hand that's pending until
    its next start. A second drift found the same day is logged, and posted the next day. Never raises but for a stop: a
    config it can't read or make sense of is a log line. Returns True, with no ⚠️, for a container that differs only in
    cores, memory, swap or CPU weight in the scheduled run (<scheduled>), which sets them next
    (resize.resize_scheduled), or leaves them to a due secret rotation's swap (whose failure then reports them:
    launch.rotation_left_size); not if that failed before with this template on this image (resize.size_hold). A
    container whose sizes are the template's has an earlier resize's entry settled (resize.settle), and the ⚠️ of one
    that kept part of a failed resize says so (resize.limits_note)."""
    try:
        cfg = pve.pvesh_json("get", g.api("/config"), "--current", "1")
        drift = template_drift(lt, g, cfg, lxc)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError, TypeError,
            AttributeError) as e:
        log.line(f"{name}: up to date; template drift not checked ({type(e).__name__})")
        return False
    small_disk_warning(lt, name, g, cfg, lxc, now, log)
    fields = {f for f, _, _ in drift}
    if lxc and not fields & {"vmids", *resize.SIZE_FIELDS.values()}:   # vmids: nothing else was compared
        resize.settle(lt, name, g, now, log)
    if not drift:
        return False
    what = drift_text(drift)
    log.line(f"{name}: up to date on {image}; template drift: {what}")
    itself = "Nothing changes a running guest by itself"
    if lxc and resize.size_only(drift):
        h = resize.size_hold(lt, name, image)
        if scheduled and not h:
            return True
        itself = "The scheduled run sets them while it runs (in its refreshWindow, if it has one)" if not h else (
            f"Setting them while it runs failed at {h.get('step')} ({times.shown_time(h.get('at'))}), and the "
            "scheduled run doesn't try again until the launch template or the image changes")
    how = ("a new VMID is a new guest, which no refresh makes: put the template's vmids back" if drift[0][0] == "vmids" else f"`{config.hint('refresh', name=name)}` applies them now with " + (
           ("a new slot from the same image, down a minute or two while its data volume moves over"
            if lt.get("dataVolume") else "no downtime (a new slot from the same image)") if lt["refresh"] == "two-slots"
           else ("no restart (set while it runs; if a secret changed or has no record, "
                 "a swap that stops it for about a minute)")
           if lxc and resize.size_only(drift)
           else "a swap onto the same image (stopped for about a minute)") + ", or its next image does")
    schedule.daily_warn(name, f"drift:{name}", now, f":warning: guest {name}: {g.word} {g.vmid} is on its target image, but "
               f"its config differs from its launch template (a template change since it was made, or a change by "
               f"hand): {what}. {itself}: {how}{resize.limits_note(name, g) if lxc else ''}", log)
    return False
