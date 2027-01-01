"""pvebakery.resize: a container's cores, memory, swap and CPU weight (its sizes, here) set while it runs, when nothing
else about it differs from its launch template, by `pvebakery refresh <name>` or the scheduled run: no stop, no new root
filesystem. A VM's go in with a swap, as before.

What Proxmox does with `set` on a running container (pve-container's src/PVE/LXC/Config.pm, vmconfig_hotplug_pending,
and pve-manager's pvestatd): cpuunits, then memory and swap, are written to its cgroup at once; cores is only written to
its config, and pvestatd gives it that many host CPUs at its next pass, some 10 s later. So a set that returned isn't
proof: the cgroup is read until it says so. `memory` can't be deleted while it runs (it stays pending), and deleting
`swap` sets the running limit to 0, not Proxmox's default, so neither line is ever deleted here: its default is written
instead. Deleting `cores` takes effect like setting it (it's in LXC_FASTPLUG_OPTIONS, which the delete branch applies at
once). A value the config already has is dropped before any of that (pve-guest-common's AbstractConfig,
cleanup_pending), so setting it again never reaches the cgroup.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import subprocess
import time

from pvebakery import common, config, configdrift, guest, instance, launch, pve, recovery, schedule, times

# config line: launch template field
SIZE_FIELDS = {"cores": "cores", "memory": "memoryMiB", "swap": "swapMiB", "cpuunits": "cpuUnits"}
LINES = {"memory": "memory", "high": "memory", "swap": "swap"}   # cgroup_sizes()'s limit: the config line it's from
CPU_UNITS_MAX = 10000   # cgroup v2's highest CPU weight
# Proxmox's, for a config without the line (cpuunits: cgroup v2's); no cores: every host core
SIZE_DEFAULTS = {"memory": 512, "swap": 512, "cpuunits": 100}
CGROUP_DIR = "/sys/fs/cgroup"
SIZE_WAIT = 60   # for pvestatd's next pass (cores); a busy node's can be late
SIZE_POLL = 2
# cgroup v2, the only one Proxmox VE 9 has: elsewhere a file is missing, grep fails, and nothing is changed
CGROUP_READ = ('cd "$1/lxc/$2" && grep -H . cpuset.cpus.effective cpu.weight memory.max memory.high '
               'memory.swap.max memory.current memory.swap.current memory.stat ../../cpuset.cpus.effective')
MIB = 2**20
BOOTING = 300   # seconds after its start in which a container's failed health check may only mean it isn't up yet
SIZE_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError, TypeError,
               AttributeError, RuntimeError)


class SizesRefused(instance.BuildFailed):
    """Proxmox answered the set itself with an error (a backup's lock, say)."""


class SizesUnchanged(instance.BuildFailed):
    """The container has the sizes it had: nothing was set, or Proxmox refused the set before it changed anything."""


def cpu_units(value):
    """The CPU weight a guest runs with, from its config's cpuunits <value> (None: no such line). A config from
    the days of cgroup v1 may have a higher one than v2 takes: the guest runs with v2's highest."""
    return SIZE_DEFAULTS["cpuunits"] if value is None else min(int(value), CPU_UNITS_MAX)


def size_only(drift, secrets=()):
    """Whether a container's drift is only what can be set while it runs."""
    return bool(drift) and not secrets and all(f in SIZE_FIELDS.values() for f, _, _ in drift)


def cpu_count(text):
    """How many CPUs a cpuset list (0-3,7) names."""
    ranges = [r.partition("-") for r in text.split(",") if r]
    return sum(int(b or a) - int(a) + 1 for a, _, b in ranges)


def cgroup_sizes(g):
    """The running container's limits and use from its cgroup, on its node: cores, memory and swap (bytes; None: no
    limit), high (memory.high, which Proxmox sets just under memory's), cpuunits (its CPU weight), host (the node's
    CPUs), and used, {memory, swap} in bytes. Memory in use leaves out the page cache on the file lists, which the
    kernel gives back when the limit drops; tmpfs files aren't on them, so they count. Raises one of SIZE_ERRORS."""
    p = launch.node_run(g.node, ["bash", "-c", CGROUP_READ, "cgroup", CGROUP_DIR, str(g.vmid)], 60)
    if p.returncode != 0:
        raise RuntimeError(f"its cgroup can't be read: {common.tail(p.stderr or 'no output', 1)}")
    files, stat = {}, {}
    for line in p.stdout.splitlines():
        name, _, value = line.partition(":")
        if name == "memory.stat":
            k, _, n = value.partition(" ")
            stat[k] = n
        else:
            files[name] = value.strip()

    def limit(name):
        return None if files[name] == "max" else int(files[name])
    return {"cores": cpu_count(files["cpuset.cpus.effective"]),
            "host": cpu_count(files["../../cpuset.cpus.effective"]),
            "cpuunits": int(files["cpu.weight"]),
            "memory": limit("memory.max"), "high": limit("memory.high"), "swap": limit("memory.swap.max"),
            "used": {"memory": int(files["memory.current"]) - int(stat["active_file"]) - int(stat["inactive_file"]),
                     "swap": int(files["memory.swap.current"])}}


def not_fitting(now, values):
    """What the container uses now (<now>, cgroup_sizes()) that the memory and swap in <values> couldn't hold, as text,
    or "". A memory limit under what's in use gets processes killed; a swap limit under it leaves the container over
    its limit until it lets go of the swap by itself, unable to swap anything else out."""
    over = []
    for k in ("memory", "swap"):
        used = -(-now["used"][k] // MIB)
        if k in values and used > int(values[k]):
            over.append(f"it uses {used} MiB of {k} now, more than {SIZE_FIELDS[k]} {values[k]}")
    return " and ".join(over)


def config_mismatch(g, values):
    """How the running container's config, with and without pending changes, differs from <values>: a list of texts."""
    wrong = []
    for args in (("--current", "1"), ()):
        cfg = pve.pvesh_json("get", g.api("/config"), *args)
        for k, want in values.items():
            have = cfg.get(k, SIZE_DEFAULTS.get(k))
            if k == "cpuunits":
                have = cpu_units(have)
            if (None if have is None else int(have)) != (None if want is None else int(want)):
                wrong.append(f"its config{'' if args else ' (pending)'} has {SIZE_FIELDS[k]} "
                             f"{'none' if have is None else have}, not {'none' if want is None else want}")
    return wrong


def size_mismatch(g, values):
    """How the running container differs from <values>, as text, or "": its config (config_mismatch) and its cgroup.
    More cores than the node has is all of them, as at a start."""
    wrong = config_mismatch(g, values)
    now = cgroup_sizes(g)
    for k, want in values.items():
        have = now[k]
        if k == "cores":
            want = min(int(want or now["host"]), now["host"])
        elif k == "cpuunits":
            want = int(want)
        else:
            want, have = int(want), None if have is None else have / MIB
        if have != want:
            wrong.append(f"it runs with {SIZE_FIELDS[k]} {'unlimited' if have is None else f'{have:g}'}, not {want}")
    return "; ".join(wrong)


def set_sizes(g, values):
    """Set <values> (config lines; cores None: no such line) on the running container, and wait until it runs with
    them. Raises SizesRefused if the set fails, or BuildFailed or one of SIZE_ERRORS after it."""
    try:
        pve.pvesh("set", g.api("/config"), *configdrift.config_args(values))
    except subprocess.CalledProcessError as e:
        raise SizesRefused("refresh", "resize", recovery.failure_text(e)) from None
    end = time.monotonic() + SIZE_WAIT
    while True:
        wrong = size_mismatch(g, values)
        if not wrong:
            return
        if time.monotonic() + SIZE_POLL > end:
            raise instance.BuildFailed("refresh", "resize", f"set on CT {g.vmid}, but not in effect after "
                                       f"{SIZE_WAIT} s: {wrong}")
        time.sleep(SIZE_POLL)


def in_config(g, values):
    """The keys of <values> whose line in the running container's config says the same: Proxmox ignores a set of
    those. One with no line isn't among them, whatever its default."""
    cfg = pve.pvesh_json("get", g.api("/config"), "--current", "1")
    return {k for k, v in values.items() if str(cfg.get(k)) == str(v)}


def limits_off(now, values, was):
    """[(config line, cgroup file, its value, what it should be)], in bytes (cpu.weight: as it is), for each limit of
    <now> (cgroup_sizes()) that is neither what Proxmox sets for <values> nor what it was before (<was>, the same; one
    from an older Proxmox may have had no memory.high). memory.high as PVE::LXC::Config's calculate_memory_constraints
    has it."""
    want = []
    if "cpuunits" in values:   # not in <was>: it should be its config's, so any other value is left over
        want.append(("cpuunits", "cpu.weight", "cpuunits", int(values["cpuunits"])))
    if "swap" in values:
        want.append(("swap", "memory.swap.max", "swap", int(values["swap"]) * MIB))
    if "memory" in values:
        m = int(values["memory"])
        want += [("memory", "memory.high", "high", (m - 128) * MIB if m >= 16384 else m * 1016 * 1024),
                 ("memory", "memory.max", "memory", m * MIB)]
    return [(line, file, now[k], n) for line, file, k, n in want if now[k] not in (n, was.get(k, n))]


def limits_left(g, old, was):
    """What a set that failed half-way left in the running container's cgroup and setting <old> again can't bring back,
    as text with the way to do it by hand, or "": a limit that is off (limits_off) while its config line is as <old>
    has it. Nothing here does it: it takes a size the container shouldn't have, written to its config first."""
    kept = in_config(g, old)
    off = [x for x in limits_off(cgroup_sizes(g), old, was) if x[0] in kept]
    if not off:
        return ""
    lines = sorted({line for line, _, _, _ in off})
    # Another value first, then the old one: 1 more, or 1 less than the highest CPU weight
    other = {k: int(old[k]) + (-1 if k == "cpuunits" and int(old[k]) >= CPU_UNITS_MAX else 1) for k in lines}
    sets = " && ".join(f"pct set {g.vmid} " + " ".join(f"--{k} {int(v[k])}" for k in lines) for v in (other, old))
    what = ", ".join(f"{file} is {now}, not {want}" if line == "cpuunits" else
                     f"{file} is {'max' if now is None else f'{now / MIB:g} MiB'}, not {want / MIB:g}"
                     for line, file, now, want in off)
    return (f"{what}, though its config is right, and Proxmox ignores a set of what the config already has. By hand, "
            f"on {g.node}: `{sets}`")


def limits_note(name, g):
    """limits_left() of <name>'s resize that wasn't put back, for its daily warnings; "" with none, or if it can't be
    read."""
    h = size_entry(name) or {}
    if h.get("step") not in (STARTED, "restore") or not isinstance(h.get("old"), dict) \
            or not isinstance(h.get("was"), dict):
        return ""
    try:
        left = limits_left(g, h["old"], h["was"])
    except SIZE_ERRORS:
        return ""
    return f". It still has part of a resize that failed: {left}" if left else ""


def sizes_back(g, old, was, log, refused):
    """The sizes from before a resize that failed, set again and read back. Returns False if nothing had changed.
    Raises BuildFailed (step restore) if that can't be told or the put-back fails, or if the container has come to use
    more than they hold: it then keeps what it has. <refused>: Proxmox answered the set with an error. A backup's lock
    stops it before it touches anything, but a cgroup write that fails comes after others may have worked (cpu.weight,
    then swap, memory.high and memory.max; PVE::CGroup::change_memory_limit), and the config is then never written
    (PVE::API2::LXC::Config). So the cgroup is compared with <was> (cgroup_sizes() before the set), memory.high too,
    and nothing is set if nothing changed. What did change can't be set back while the config still has the old value
    (limits_left): a failed put-back too, which says how to do it by hand. A set that timed out or was cut off may
    still land on another node, so there the old sizes are always set."""
    text = sizes_text(old)
    changed, left = not refused, ""
    try:
        g.follow()   # wherever HA has it now
        now = cgroup_sizes(g)
        if refused and not config_mismatch(g, old) and not limits_off(now, old, was):
            return False
        changed = True
        over = not_fitting(now, old)
        if over:
            raise RuntimeError(over)
        kept = in_config(g, old) if refused else ()   # their sets would be ignored, and waited for in vain
        todo = {k: v for k, v in old.items() if k not in kept}
        try:
            if todo:
                set_sizes(g, todo)
        except instance.BuildFailed:
            left = limits_left(g, old, was)
            if not left:
                raise
        left = left or limits_left(g, old, was)
        if left:
            raise instance.BuildFailed("refresh", "restore", left)
    except (*SIZE_ERRORS, instance.BuildFailed) as e:
        log.line(f"{g.name}: putting {text} back failed too: {recovery.failure_text(e)}")
        state = ("still has part of the new sizes" if left else "may still have the new sizes" if changed
                 else "couldn't be checked after its new sizes were refused")
        raise instance.BuildFailed("refresh", "restore", f"CT {g.vmid} {state}: putting {text} back failed "
                                   f"({recovery.failure_text(e)})") from None
    return True


def sizes_text(values):
    return ", ".join(f"{SIZE_FIELDS[k]} {'none' if v is None else v}" for k, v in values.items())


# A container's resize has an entry in holds.json from before its sizes are set, as a swap has its marker: {image,
# template (launch.template_hash), step, at, old (its sizes before), was (its cgroup's memory, high and swap before, in
# bytes)}. <step> is STARTED until it ends; one that ended
# well, or changed nothing, leaves none. A failed one's is the step that failed: a hold (size_hold()). STARTED (the run
# was killed) or restore (the put-back failed) on a container that has the template's sizes means nothing has checked
# them: settle() does, in the next up-to-date pass.
STARTED = "started"


def size_hold_key(name):
    """<name>'s resize in holds.json: a key of its own (a template's name has no colon), beside the entry its image's
    hold or its failed rotation uses."""
    return f"size:{name}"


def size_entry(name):
    """<name>'s resize entry, or None (an unreadable holds.json has none)."""
    try:
        h = common.load_json(launch.holds_path()).get(size_hold_key(name))
    except (OSError, ValueError, AttributeError):
        return None
    return h if isinstance(h, dict) else None


def size_hold(lt, name, image):
    """<name>'s resize that failed on <image> with this launch template, or None: the scheduled run doesn't try it
    again; the guest's up-to-date pass still runs. One that was cut off (STARTED) didn't fail: tried again."""
    h = size_entry(name)
    return h if (h and h.get("step") != STARTED and h.get("image") == image
                 and h.get("template") == launch.template_hash(lt)) else None


def write_size_entry(name, entry, log):
    """<name>'s resize entry becomes <entry> (None: removed). True if holds.json says so now; one that can't be written
    (no quorum) is a log line."""
    try:
        try:
            holds = common.load_json(launch.holds_path())
        except ValueError:
            log.line(f"refresh {name}: holds.json unreadable; replaced")
            holds = {}
        key = size_hold_key(name)
        if holds.get(key) != entry:
            holds[key] = entry
            if entry is None:
                del holds[key]
            common.write_json(launch.holds_path(), holds)
        return True
    except (OSError, ValueError) as e:
        log.line(f"refresh {name}: its resize not recorded in holds.json ({type(e).__name__})")
        return False


def booting(g):
    """Whether the container started less than BOOTING seconds ago (after a power loss, say)."""
    up = pve.pvesh_json("get", g.api("/status/current")).get("uptime")
    return up is not None and int(up) < BOOTING


def settle(lt, name, g, now, log):
    """A resize entry of a running container that has its template's sizes, in the up-to-date pass or while its swap
    waits (size_waits). One that failed and was put back is over: the template went back to the old sizes, or someone
    set the new ones by hand. One that nothing checked (cut off, or its put-back failed) is checked now, sizes in effect
    and health check: passed, it's over; else a ⚠️ a day, and the next pass checks again. A health check that fails
    while it boots is left to the next pass, with no ⚠️. Never raises but for a stop."""
    h = size_entry(name)
    if not h:
        return
    step = h.get("step")
    if step in (STARTED, "restore"):
        left = ""
        try:
            values = {k: lt[f] for k, f in SIZE_FIELDS.items() if f in lt}
            old, was = h.get("old") or {}, h.get("was") or {}
            # What a limit was before counts only where the size is the same as then
            was = {k: was[k] for k in was if str(old.get(LINES[k], values.get(LINES[k]))) == str(values.get(LINES[k]))}
            left = limits_left(g, values, was)
            wrong = left or size_mismatch(g, values)
            if not wrong and not g.healthy():
                if booting(g):
                    log.line(f"{name}: it fails its health check, but has just started: the size an unfinished resize "
                             "left it is checked at the next pass")
                    return
                wrong = "it fails its health check"
        except (*SIZE_ERRORS, instance.BuildFailed) as e:
            if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
                raise
            wrong = f"it can't be checked ({recovery.failure_text(e)})"
        if wrong:
            old = h.get("old") if isinstance(h.get("old"), dict) else {}
            was = ", ".join(f"{SIZE_FIELDS.get(k, k)} {'none' if v is None else v}" for k, v in old.items())
            text = (f"CT {g.vmid} has its launch template's size from a resize that "
                    + ("was cut off" if step == STARTED else "failed and couldn't be put back")
                    + f" ({times.shown_time(h.get('at'))}), and {wrong}")
            log.line(f"{name}: {text}")
            schedule.daily_warn(name, f"size:{name}", now, f":warning: guest {name}: {text}. " + (
                "" if left else f"It had {was or 'unknown'} before: put that in its launch template if the new size is "
                                "the cause. ") + "Each run checks it again", log)
            return
        log.line(f"{name}: the size an unfinished resize left it is checked now")
    write_size_entry(name, None, log)


def size_waits(lt, name, vmid, image, now, log, busy=False, rotation=False):
    """A scheduled or build's refresh whose swap onto the new <image> is held, or waits for an idle guest (<busy>): a
    container's changed size waits with it, as the swap applies it, and that's a ⚠️ a day. So is one whose secret
    rotation's swap, onto the same image, just failed (<rotation>, launch.rotation_left_size). With its size as the
    template's, an earlier resize's entry is settled, as in the up-to-date pass, which doesn't run meanwhile. Never
    raises but for a stop."""
    try:
        node = launch.guest_node(vmid) if vmid else None
        if not node:
            return
        g = guest.CtGuest(lt, vmid, log)
        g.node = node
        if not g.ours() or g.status() != "running":
            return
        cfg = pve.pvesh_json("get", g.api("/config"), "--current", "1")
        found = configdrift.template_drift(lt, g, cfg, True)
        drift = [d for d in found if d[0] in SIZE_FIELDS.values()]
    except (*SIZE_ERRORS, instance.BuildFailed) as e:
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
            raise
        log.line(f"{name}: its size not compared with its launch template's ({type(e).__name__})")
        return
    if not drift:
        if not any(f == "vmids" for f, _, _ in found):   # else nothing else was compared
            settle(lt, name, g, now, log)
        return
    text = f"CT {vmid}'s size differs from its launch template ({configdrift.drift_text(drift)}) and " + (
        "wasn't set: the swap of its secret rotation, which sets it too, failed" if rotation else
        f"waits for its swap onto {image}, which " + ("waits until the guest is idle" if busy else "is held"))
    log.line(f"{name}: {text}")
    hint = config.hint("refresh_force" if busy else "refresh", name=name)
    schedule.daily_warn(name, f"size:{name}", now, f":warning: guest {name}: {text}. `{hint}` "
                        f"{'tries that swap again' if rotation else 'swaps it'} now{limits_note(name, g)}", log)


def resize_scheduled(lt, name, cur, now, log):
    """resize_ct for the scheduled run, on a container configdrift.drift_warning says is due. Where nothing was changed
    (it uses more than the new limit, a backup holds its lock), a ⚠️ a day and no ❌: the next run tries again, and a
    size that never fits isn't a failure every run."""
    try:
        summary = resize_ct(lt, name, cur, now, log)
    except SizesUnchanged as e:
        log.line(f"{name}: up to date; {e.detail}. The next scheduled run tries again")
        schedule.daily_warn(name, f"size:{name}", now, f":warning: guest {name}: {e.detail}. Each scheduled run tries "
                            "again", log)
        return None
    if not summary:
        return None
    if getattr(log, "resized", None) is None:
        log.resized = set()
    log.resized.add(name)
    return f"{summary} (the scheduled run)"


def resize_ct(lt, name, cur, now, log):
    """The template's cores, memory, swap and CPU weight on running container <name>, whose guest differs in nothing
    else (size_only): checked against what it uses now, set, read back, then its health check. A failure or a stop after
    that puts the old sizes back. guests.json isn't touched: the drift check reads the guest's own config. Returns the
    ✅'s summary, or None if the drift has gone since it was read. The memory check can't rule out a container that grows
    in the moment before the set.

    Its entry in holds.json (above) is written before the set, or nothing is set: a run killed outright (SIGKILL, the
    node down) leaves it for settle(). A failure once anything had changed is recorded there whoever asked for the
    resize, so the scheduled run doesn't set and put back the same sizes every night (the exception's size_held says it
    was). One that changed nothing (SizesUnchanged), or a stop whose put-back worked, is tried again."""
    vmid = cur["active"]
    g = guest.CtGuest(lt, vmid, log)
    try:
        g.node = launch.guest_node(vmid)
        cfg = pve.pvesh_json("get", g.api("/config"), "--current", "1")
        new, old, drift = configdrift.drift_config(lt, g, cfg, True)
        was = cgroup_sizes(g)
    except SIZE_ERRORS as e:
        raise unchanged("resize", f"CT {vmid}'s sizes not read ({recovery.failure_text(e)}): nothing changed") from None
    if not drift:
        log.line(f"{name}: up to date; the template drift has gone since it was read (fixed by hand?): nothing to "
                 "apply")
        return None
    what = configdrift.drift_text(drift)
    if not size_only(drift):
        raise unchanged("drift", f"CT {vmid}'s config changed while it was read ({what}): nothing changed")
    over = not_fitting(was, new)
    if over:
        raise unchanged("resize", f"{what} not applied to CT {vmid}: {over}. Nothing changed")
    old = {k: SIZE_DEFAULTS.get(k) if v is None else v for k, v in old.items()}
    if "cpuunits" in old:   # Proxmox sets a higher one as v2's highest, so it would never read back as it was
        old["cpuunits"] = str(cpu_units(old["cpuunits"]))
    before = size_entry(name)
    was = {k: was[k] for k in LINES}
    if before and before.get("step") in (STARTED, "restore") and isinstance(before.get("was"), dict) \
            and {k: str(v) for k, v in old.items()} == {k: str(v) for k, v in dict(before.get("old") or {}).items()}:
        was.update(before["was"])   # an earlier resize from the same sizes may have left its own limits
    entry = {"image": cur["image"], "template": launch.template_hash(lt), "step": STARTED, "at": times.stamp(now),
             "old": old, "was": was}
    if not write_size_entry(name, entry, log):
        raise unchanged("resize", f"{what} not applied to CT {vmid}: holds.json can't be written, so a resize cut off "
                        "half-way would go unnoticed. Nothing changed")
    try:
        set_sizes(g, new)
        if not g.healthy():
            raise instance.BuildFailed("refresh", "health check", f"CT {vmid} failed its health check after {what} was "
                                       "set while it ran")
    except BaseException as e:   # a SIGTERM included: a stop now waits until the old sizes are back
        refused = isinstance(e, SizesRefused)
        stopped = not isinstance(e, Exception) or (isinstance(e, instance.BuildFailed) and e.stage == "stopped")
        with recovery.stop_deferred():
            log.line(f"{name}: resize failed ({recovery.failure_text(e)}); putting the old sizes back")
            try:
                changed = sizes_back(g, old, was, log, refused)
            except instance.BuildFailed as r:
                held = write_size_entry(name, dict(entry, step="restore"), log)
                raise marked(recovery.restore_failed(e, r), held and not stopped) from None
            if stopped or not changed:   # as before it began: an earlier failure's hold still stands
                write_size_entry(name, before, log)
                held = False
            else:
                held = write_size_entry(name, dict(entry, step=e.step if isinstance(e, instance.BuildFailed)
                                                   else "resize"), log)
            if not changed:
                raise unchanged("resize", f"{what} not applied to CT {vmid} ({recovery.failure_text(e)}). It still has "
                                "its old sizes") from None
            if isinstance(e, instance.BuildFailed) and not refused:
                raise marked(instance.BuildFailed(e.stage, e.step, f"{e.detail}. CT {vmid} has its old sizes"),
                             held) from None
            if isinstance(e, Exception):
                raise marked(instance.BuildFailed(
                    "refresh", "resize", f"{what} not applied to CT {vmid} ({recovery.failure_text(e)}). "
                    + ("Part of it had been: it has its old sizes again" if refused else "It still has its old sizes")),
                    held) from None
            raise
    write_size_entry(name, None, log)   # if it can't be: settle() checks it once more and removes it
    return f"{name}: {what} applied to CT {vmid} while it ran, with no restart"


def unchanged(step, detail):
    return marked(SizesUnchanged("refresh", step, detail), False)


def marked(e, held):
    """<e> as a resize's failure, for refresh_one: <held>, whether the scheduled run leaves it."""
    e.size_held = held
    return e
