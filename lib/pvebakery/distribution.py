"""pvebakery.distribution: distribution and the lifecycle: every published image
on every online node, old builds pruned (the runner's into the recycle bin, recycle.py), manifests and baselines
copied (distribute()).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import types

from pvebakery import common, config, guest, launch, parentdefs, pve, recycle, schedule, times, upstream


# ---- distribution, lifecycle and the CVE scan ----------------------------------------------------------------
CLUSTER_RECORDS = config.CFG["state.records"]
LXC_EXT = ".tar.zst"   # an LXC image (in <STORAGE>:vztmpl); a VM image is a .qcow2 (in :import)

IMAGE_RE = re.compile(re.escape(config.IMAGE_PREFIX) + r"-([a-z0-9][a-z0-9-]*)-"                       # recipe
                      r"((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"   # version
                      r"-([1-9][0-9]*)(?:\.qcow2|\.tar\.zst)")                 # build
# A parent's cached builds: parentdefs.parent_of_file (each built-in parent's file_re).
COPY_TIMEOUT = 600
# distribute() as a whole, so a stuck node can't push its caller past a TimeoutStartSec=30min; copies left over
# wait for the next apply. Checked before each node's journal pruning and before each copy starts, and each copy's
# transfer, hash check and rename get only what's left of it (at least COPY_FLOOR s each, plus a minute for a failed
# copy's clean-up), so a copy that starts just in time overruns it by minutes, not by COPY_TIMEOUT twice. The
# baselines and manifests after a node's images (small files) still start after it, but their listing and each
# copy step get the same deadline, so a stuck node costs COPY_FLOOR per step, not COPY_TIMEOUT.
DISTRIBUTE_BUDGET = 900
COPY_FLOOR = 30


def image_dir(name):
    """Where an image or parent file lives on a node: <STORAGE>:vztmpl for an LXC one, :import for a VM one. Our own
    images are told by their extension; a parent's file by its parent's kind, since a container template may be a
    .tar.xz (Proxmox's AlmaLinux one) as well as a .tar.zst."""
    p = parentdefs.parent_of_file(name)
    lxc = p.kind == "lxc" if p else name.endswith(LXC_EXT)
    return config.VZTMPL_DIR if lxc else config.IMPORT_DIR


def image_key(name):
    m = IMAGE_RE.fullmatch(name)
    return (m.group(1), tuple(int(x) for x in m.group(2).split(".")), int(m.group(3))) if m else None


def copy_time(deadline):
    """A copy step's timeout: COPY_TIMEOUT, or what's left before <deadline> (time.monotonic()), at least COPY_FLOOR."""
    return COPY_TIMEOUT if deadline is None else max(COPY_FLOOR, min(COPY_TIMEOUT, deadline - time.monotonic()))


def put_file(node, src, dst, algo, digest, what, deadline=None):
    """<src> (a path, or bytes) to <node> as <dst>.part, its <algo>sum (sha512, sha256) checked there, then renamed
    into place. On any failure (a timeout, a broken transfer, a mismatch) the .part is removed, best effort, before the
    error goes on: a killed copy mustn't leave a partial file behind. A .part isn't a volume
    Proxmox lists, and the next copy overwrites one a failed removal leaves."""
    target = f"root@{node}"
    part = shlex.quote(dst + ".part")   # config paths: any characters
    try:
        if isinstance(src, bytes):
            subprocess.run(pve.node_ssh(node, target, f"cat > {part}"), input=src, check=True, capture_output=True,
                           timeout=copy_time(deadline))
        else:
            with open(src, "rb") as f:
                subprocess.run(pve.node_ssh(node, target, f"cat > {part}"), stdin=f, check=True,
                               capture_output=True, timeout=copy_time(deadline))
        got = pve.run(pve.node_ssh(node, target, f"{algo}sum {part}"), timeout=copy_time(deadline)).split()[0]
        if got != digest:
            raise RuntimeError(f"{what} on {node}: {algo} {got[:12]}… isn't {digest[:12]}…")
        pve.run(pve.node_ssh(node, target, shlex.join(["mv", "-f", dst + ".part", dst])), timeout=copy_time(deadline))
    except BaseException:   # BuildFailed from a stop too: the .part goes, then the error carries on
        try:
            pve.run(pve.node_ssh(node, target, shlex.join(["rm", "-f", dst + ".part"])), timeout=60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            pass
        raise


def copy_image(node, path, digest, log, deadline=None):
    """Copy <path> into <node>'s <STORAGE>:import or :vztmpl (image_dir), sha512 checked (put_file)."""
    name = os.path.basename(path)
    put_file(node, path, f"{image_dir(name)}/{name}", "sha512", digest, name, deadline)
    log(f"distribute: {name} copied to {node}, sha512 checked")


def running_images():
    """The images the cluster's pipeline guests run now, as an audit of running guests reads them (the
    `<NOTE_PREFIX>-image:` note of every guest tagged GUEST_TAG, VMs and containers, on any node), or None when they
    can't all be read: then no baseline is deleted anywhere (sync_baselines), so a failed listing never stops an
    audit, and no recipe image beyond the newest `keep` is pruned (distribute), so none a guest runs goes."""
    try:
        out = set()
        for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"):
            if guest.GUEST_TAG not in str(g.get("tags", "")).split(";"):
                continue
            if g.get("status") == "unknown":   # its node is offline: its note can't be read now
                return None
            cfg = pve.pvesh_json("get", f"/nodes/{g['node']}/{g['type']}/{g['vmid']}/config")
            m = guest.NOTE_IMAGE.search(str(cfg.get("description", "")))
            if m:
                out.add(m.group(1))
        return out
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        print(f"{config.LOG_PREFIX}: the guests' images can't be listed ({type(e).__name__}); no baseline deleted, "
              "no image pruned",
              file=sys.stderr)
        return None


def sync_baselines(node, local, wanted, log, running=None, manifests=None, deadline=None):
    """The baseline (each file's sha256 and every entry's metadata) of each wanted image, and of every image a
    guest still runs (<running>, from running_images(): a guest stuck on an older image, say after failed refreshes,
    stays audited), in LIB/baselines/ on <node>, where an audit of running guests reads it for the guests
    that run there; others' baselines removed, unless <running> is None (the guests couldn't be listed)."""
    bdir = os.path.join(config.LIB, "baselines")
    want = {m["baseline"]["file"]: m["baseline"]["sha256"] for m in wanted.values() if m.get("baseline")}
    for ms in (manifests or {}).values():
        for m in ms:
            if m.get("baseline") and m.get("image") in (running or ()):
                want[m["baseline"]["file"]] = m["baseline"]["sha256"]
    if node == local:
        if running is None:
            return
        binned = recycle.in_bin()   # an image in the bin keeps its baseline here, for when it's pinned again
        want.update({m["baseline"]["file"]: m["baseline"]["sha256"] for ms in (manifests or {}).values() for m in ms
                     if m.get("baseline") and m.get("file") in binned})
        have = set(os.listdir(bdir)) if os.path.isdir(bdir) else set()
        for f in have - set(want):
            if re.fullmatch(re.escape(config.IMAGE_PREFIX) + r"-[a-z0-9.-]+\.files\.gz", f):
                os.remove(os.path.join(bdir, f))
        return
    if not want and running is None:   # nothing to send and nothing it may remove: no SSH to the node at all
        return
    # With nothing to send (no image has a baseline yet) the clean-up below still runs
    have = set(pve.run(pve.node_ssh(node, f"root@{node}", f"mkdir -p {shlex.quote(bdir)} && ls -1 {shlex.quote(bdir)}"),
                   timeout=min(300, copy_time(deadline))).split())
    for f, digest in sorted(want.items()):
        if f in have or not os.path.exists(os.path.join(bdir, f)):   # not on the runner either: nothing to send
            continue
        put_file(node, os.path.join(bdir, f), f"{bdir}/{f}", "sha256", digest, f, deadline)
        log(f"distribute: baseline {f} copied to {node}")
    for f in sorted(have - set(want)) if running is not None else []:
        if re.fullmatch(re.escape(config.IMAGE_PREFIX) + r"-[a-z0-9.-]+\.files\.gz", f):
            pve.run(pve.node_ssh(node, f"root@{node}", shlex.join(["rm", "-f", f"{bdir}/{f}"])),
                    timeout=min(300, copy_time(deadline)))


MANIFEST_RE = re.compile(r"\d+\.\d+\.\d+-[1-9][0-9]*\.json")


def sync_manifests(node, local, log, deadline=None):
    """Every manifest in LIB/images/<recipe>/ on <node> too, so a node that becomes the runner
    knows every published image (target images, pins, the lifecycle). Manifests never change once written, so only
    missing ones are copied (sha256 checked); none is removed."""
    if node == local:
        return
    base = os.path.join(config.LIB, "images")
    for rn in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", rn):
            continue
        rdir = os.path.join(base, rn)
        mine = {f for f in os.listdir(rdir) if MANIFEST_RE.fullmatch(f)}
        if not mine:
            continue
        q = shlex.quote(rdir)
        have = set(pve.run(pve.node_ssh(node, f"root@{node}", f"mkdir -p {q} && ls -1 {q}"),
                       timeout=min(300, copy_time(deadline))).split())
        for f in sorted(mine - have):
            with open(os.path.join(rdir, f), "rb") as fh:
                data = fh.read()
            put_file(node, data, f"{rdir}/{f}", "sha256", hashlib.sha256(data).hexdigest(), f"manifest {rn}/{f}",
                     deadline)
            log(f"distribute: manifest {rn}/{f} copied to {node}")


def remove_file(node, local, name, log, to_bin=False):
    """Delete one of our files from <node>'s <STORAGE>:import or :vztmpl (names are checked against our patterns
    first). <to_bin>: an image of ours on the runner goes into the recycle bin (recycle.py) instead."""
    if not (IMAGE_RE.fullmatch(name) or parentdefs.parent_of_file(name)):
        raise RuntimeError(f"{name} isn't one of ours; not deleting it")
    if node == local and to_bin and IMAGE_RE.fullmatch(name):
        recycle.put(os.path.join(image_dir(name), name), log)
        return
    if node == local:
        os.remove(os.path.join(image_dir(name), name))
    else:
        pve.run(pve.node_ssh(node, f"root@{node}", shlex.join(["rm", "-f", f"{image_dir(name)}/{name}"])))
    log(f"lifecycle: {name} deleted on {node}")


def newest_manifests(tree):
    """{recipe: [manifest, …]} newest built first (not highest version: a reverted version bump builds a lower
    version that is still the newest), from this node's records of published images."""
    out = {}
    base = os.path.join(config.LIB, "images")
    for rn in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        ms = []
        for f in os.listdir(os.path.join(base, rn)):
            try:
                with open(os.path.join(base, rn, f), encoding="utf-8") as fh:
                    ms.append(json.load(fh))
            except (ValueError, OSError):
                continue
        ms = [m for m in ms if image_key(m.get("file", ""))]
        ms.sort(key=lambda m: (times.time_key(m.get("created")), image_key(m["file"])[2]), reverse=True)
        out[rn] = ms
    return out


# Images checked against their manifest's sha512 in this refresh run (refresh_all clears it), by (node, file, sha512):
# a run that refreshes several guests from one image hashes it once per node.
_VERIFIED = set()


class Unreadable(RuntimeError):
    """verify_image couldn't read the file to hash it (an SSH failure, a timeout): a temporary problem, retried, not
    held as a refused image is."""


def verify_image(node, name):
    """Raise RuntimeError unless image <name> in <node>'s storage is the file its manifest records (sha512), or
    Unreadable if it can't be hashed now. A guest is only ever made or refreshed from a published image: a file of that
    name that pvebakery didn't publish (planted in the storage, a pin with no manifest, a copy gone bad) is refused,
    not imported. The check and the import both go by file name, and a run hashes each image once per node, so a file
    replaced on that node between the check and a later import in the same run, by anyone who can write the storage,
    isn't hashed again."""
    m = next((m for ms in newest_manifests(None).values() for m in ms if m.get("file") == name), None)
    if not m or not re.fullmatch(r"[0-9a-f]{128}", str(m.get("sha512", ""))):
        raise RuntimeError(f"{name}: no manifest of a published image records its sha512; not using it")
    key = (node, name, m["sha512"])
    if key in _VERIFIED:
        return
    path = os.path.join(image_dir(name), name)
    try:
        got = common.sha512(path) if node == pve.here() else pve.run_on(node, ["sha512sum", path], 1800).split()[0]
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, IndexError) as e:
        raise Unreadable(f"{name} on {node}: can't read it to check ({type(e).__name__})") from None
    if got != m["sha512"]:
        fix = (f"Delete that file on {node}: the next distribute copies the published one there again"
               if node != pve.here() else
               "This is the runner's own copy, the one every node's is copied from: rebuild the image, or copy a good "
               "one back from another node and check its sha512 against the manifest")
        raise RuntimeError(f"{name} on {node}: sha512 {got[:12]}… isn't its manifest's {m['sha512'][:12]}…; "
                           f"not using it. {fix}")
    _VERIFIED.add(key)


DEFAULT_KEEP = 5   # lifecycle.keep when no distribution file sets it


def lifecycle_keep(tree):
    """The newest builds each node keeps per recipe and per parent (of a parent no recipe names, none that cache()
    recorded): the smallest lifecycle.keep any distribution file sets, else DEFAULT_KEEP."""
    given = [d["lifecycle"]["keep"] for d in tree["distribution"].values()
            if isinstance(d.get("lifecycle"), dict) and d["lifecycle"].get("keep") is not None]
    return min(given) if given else DEFAULT_KEEP


def cached_parent_files():
    """The parent file names parents.json (config.PARENTS_RECORD) records, any parent, any build: every build cache()
    resolved, downloaded or found already there.
    An empty set when it's missing or can't be read, and a malformed entry (a parent's or a build's) is skipped:
    then no build it would name is deleted beyond `keep`, so a bad record only delays that clean-up
    (parents.read_record keeps a corrupt one aside, at the next cache)."""
    try:
        with open(config.PARENTS_RECORD, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError):
        return set()
    builds = [v.get("builds") for v in record.values() if isinstance(v, dict)] if isinstance(record, dict) else []
    return {b["file"] for bs in builds if isinstance(bs, dict) for b in bs.values()
            if isinstance(b, dict) and isinstance(b.get("file"), str)}


def held_warning(held_on, keep, log, now=None):
    """While the guests' images can't all be read the prune is held everywhere and storage grows by each build: a
    ⚠️ at most once a day (schedule.daily_warn), on top of each node's log line. Not an age limit: an image a guest
    on an offline node runs is the one it would be remade from, so it stays however long the node is gone."""
    total = sum(held_on.values())
    schedule.daily_warn("lifecycle", "lifecycle:held", now or times.utc_now(),
                        f":warning: lifecycle: {total} image(s) beyond the newest {keep} kept on "
                        f"{', '.join(f'{n} ({c})' for n, c in sorted(held_on.items()))}: the guests' images can't "
                        f"all be read (a node with one of our guests offline, or pvesh failing), so nothing of ours "
                        f"is pruned and storage grows by each build until they can", types.SimpleNamespace(line=log))


def unbin_pins(tree, log=print):
    """Each image a launch template pins that's in this node's recycle bin, back into its storage (distribute; and
    a refresh first, so a guest on this node can use it at once). Never raises: a failure is a log line."""
    for f in sorted({lt["pin"] for lt in tree["launch-templates"].values() if lt.get("pin")}):
        try:
            recycle.take_out(f, image_dir(f), log)
        except OSError as e:
            log(f"lifecycle: {f} not taken out of the recycle bin on {pve.here()}: {type(e).__name__}: {e}")


def distribute(tree, log=print):
    """Every node online: the newest KEEP images of every recipe (copied if missing, sha512 checked), older ones
    of ours deleted unless pinned or a guest still runs them (the runner's go into the recycle bin, recycle.py),
    parent builds beyond the newest KEEP deleted, and every build cache() recorded (cached_parent_files) of a parent
    no recipe in <tree> names (parentdefs.named_parents).
    Returns the number of failures; one node failing doesn't stop the others. Also writes each recipe's current and
    previous manifests to the cluster filesystem. Safe to repeat (a caller may run it on every apply; a build runs it
    after publishing)."""
    # A distribution file holds only lifecycle.keep: every image goes to every online node's <STORAGE>:import (VM)
    # or :vztmpl (LXC).
    keep = lifecycle_keep(tree)
    # A parent no recipe names any more keeps no build cache() recorded: cache() fetches it again if a recipe names it
    # later. Only the files parents.json records (a build there when cache() ran is recorded too, however it got
    # there): one of the same name it never recorded is only trimmed to the newest `keep`, as before. Safe beside a
    # build: distribute runs under run.lock, as a build does (a build distributes when it's done), so no build is
    # creating its instance from a parent file deleted here; and a build's recipe is in its own tree.
    named = parentdefs.named_parents(tree)
    downloaded = cached_parent_files()
    local = pve.here()
    try:
        nodes, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        log(f"distribute: can't list the cluster's nodes ({type(e).__name__}: {e})")
        return 1
    for n in offline:
        log(f"distribute: {n} offline, skipped (the next apply catches it up)")
    manifests = newest_manifests(tree)
    created = {m["file"]: times.time_key(m.get("created")) for ms in manifests.values() for m in ms}
    # A launch template's pin (a rollback through a PR) is kept, and copied, however old it is.
    pins = {lt["pin"] for lt in tree["launch-templates"].values() if lt.get("pin")}
    # The recycle bin, before `wanted` is read: a pinned image in it comes back out (and so is copied out again),
    # then the bin's expired images go. A failure never stops the distribute: the next apply tries again.
    days = recycle.days_of(tree)
    unbin_pins(tree, log)
    try:
        recycle.expire(days, log)
    except OSError as e:
        log(f"lifecycle: the recycle bin on {local} not expired: {type(e).__name__}: {e}")
    wanted = {m["file"]: m for ms in manifests.values() for m in ms[:keep]
              if os.path.exists(os.path.join(image_dir(m["file"]), m["file"]))}
    for ms in manifests.values():
        for m in ms:
            if m["file"] in pins and os.path.exists(os.path.join(image_dir(m["file"]), m["file"])):
                wanted[m["file"]] = m
    # An image a guest still runs is never pruned, however old: a guest left on it (a refresh held after a failure,
    # a template moved to another recipe) keeps its image to be remade from. None: the guests' images can't all be
    # read, so no recipe image beyond the newest `keep` is pruned anywhere until they can.
    running = running_images()

    def ours(n):
        return pve.cached_files(n, "import") | pve.cached_files(n, "vztmpl")

    told = set()   # (node, line): prune runs again after a copy; each line once per node
    cleared = set()   # unnamed parents whose recorded builds are being deleted: one line each, not one per node
    held_on = {}   # node -> images held past keep because the guests' images can't be read

    def tell(n, line):
        if (n, line) not in told:
            told.add((n, line))
            log(line)

    def in_use(f):
        return f.removesuffix(LXC_EXT).removesuffix(".qcow2") in running

    def prune(n):
        """Lifecycle on <n>: per recipe the newest `keep` builds (never one the runner still wants, nor one a guest
        still runs), and the newest `keep` builds of each parent; of a parent no recipe names, none that cache()
        recorded."""
        have = ours(n)
        mine, held = {}, []
        for f in have:
            k = image_key(f)
            if k:
                mine.setdefault(k[0], []).append(f)
        for files in mine.values():
            # Newest built first: by the manifest's time, else (a file with no manifest here) its build number,
            # which only ever grows per recipe.
            files.sort(key=lambda f: (created.get(f, times.OLDEST), image_key(f)[2]), reverse=True)
            for f in files[keep:]:
                if f in wanted:
                    continue
                if running is None:
                    held.append(f)
                    continue
                if in_use(f):
                    tell(n, f"lifecycle: {f} kept on {n}: a guest still runs it")
                    continue
                remove_file(n, local, f, log, to_bin=days > 0)
        if held:   # one line per node, not one per file
            held_on[n] = max(held_on.get(n, 0), len(held))
            tell(n, f"lifecycle: {n}: {len(held)} image(s) beyond the newest {keep} kept: the guests' images can't be "
                 "read")
        for p in parentdefs.BUILTIN.values():
            # Newest first by the version in the name, in Debian's order (13.10-1 after 13.9-1), not the name's
            builds = (f for f in have if p.file_re.fullmatch(f))
            for i, f in enumerate(sorted(builds, key=lambda f: upstream.vkey(p.file_re.fullmatch(f).group(1)),
                                         reverse=True)):
                unnamed = p.name not in named and f in downloaded
                if unnamed and i < keep and p.name not in cleared:
                    cleared.add(p.name)
                    log(f"lifecycle: {p.name}: no recipe names it, so every build cache() recorded is cleared")
                if i >= keep or unnamed:
                    remove_file(n, local, f, log)

    def failed(n, e):
        detail = getattr(e, "stderr", None) or str(e)
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        log(f"distribute: {n}: FAILED: {type(e).__name__}: {' '.join(str(detail).split())[-300:]}")

    errors = (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
              TypeError, OSError)
    deadline = time.monotonic() + DISTRIBUTE_BUDGET
    fails, failed_nodes = 0, []
    for n in nodes:
        if time.monotonic() < deadline:   # inside the step's budget too; the next apply catches up
            launch.prune_journals(n, log)   # exported journals after 90 days; never fails the node
        try:   # prune first, so a node short of space makes room before anything is copied to it
            prune(n)
        except errors as e:
            failed(n, e)
            fails += 1
            failed_nodes.append(n)
            continue
        try:
            have = ours(n)
            copied = False
            for f, m in sorted(wanted.items()):
                if f in have or n == local:   # the runner holds every published image already
                    continue
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the step's {DISTRIBUTE_BUDGET} s are used up; {f} waits for the next apply")
                free = pve.free_gib(n)
                if free < config.MIN_FREE_GIB + m["size"] / 2**30:
                    raise RuntimeError(f"only {free:.1f} GiB free in {config.STORAGE}; {f} not copied")
                copy_image(n, os.path.join(image_dir(f), f), m["sha512"], log, deadline)
                copied = True
            if copied:
                prune(n)
            sync_baselines(n, local, wanted, log, running, manifests, deadline)
            sync_manifests(n, local, log, deadline)
        except errors as e:
            failed(n, e)
            fails += 1
            failed_nodes.append(n)
    for rn, ms in manifests.items():
        if ms:
            try:
                common.write_json(os.path.join(CLUSTER_RECORDS, f"{rn}.json"),
                           {"current": ms[0], "previous": ms[1] if len(ms) > 1 else None})
            except OSError as e:   # /etc/pve read-only without quorum: the next apply writes it
                log(f"distribute: {CLUSTER_RECORDS}/{rn}.json not written ({e})")
    if held_on:
        held_warning(held_on, keep, log)
    # Only the nodes whose distribution went through (a failed one may lack the image)
    ok = [n for n in nodes if n not in failed_nodes]
    for rn, ms in manifests.items():
        if ms:
            log(f"{config.LOG_PREFIX}: {ms[0]['image']} on {', '.join(ok) or 'no node'}"
                + (f" ({', '.join(failed_nodes)} failed)" if failed_nodes else ""))
    return fails
