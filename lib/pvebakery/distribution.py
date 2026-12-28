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

from pvebakery import cluster, common, config, guest, launch, parentdefs, pve, recycle, room, schedule, times, upstream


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
# The archive (hooks.archive, hooks.restore; empty: not set). The lifecycle hands an image it is about to delete to
# hooks.archive, once per image and run, on one node, and deletes it on every node only once the hook has exited 0;
# `restore-image` gets one back through hooks.restore, its sha512 checked against its manifest. Each archive gets
# copy_time(deadline), as a copy does; a restore, run by hand, RESTORE_TIMEOUT.
ARCHIVE_HOOK = tuple(config.CFG["hooks.archive"] or ())
RESTORE_HOOK = tuple(config.CFG["hooks.restore"] or ())
RESTORE_TIMEOUT = 3600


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


def sync_baselines(node, local, wanted, log, running=None, manifests=None, deadline=None, clear=True):
    """The baseline (each file's sha256 and every entry's metadata) of each wanted image, and of every image a
    guest still runs (<running>, from running_images(): a guest stuck on an older image, say after failed refreshes,
    stays audited), in LIB/baselines/ on <node>, where an audit of running guests reads it for the guests
    that run there; others' baselines removed, unless <running> is None (the guests couldn't be listed) or, on
    another node than the runner, <clear> is False."""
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
    for f in sorted(have - set(want)) if clear and running is not None else []:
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


PARENT_RM = 30   # seconds a node gets to delete a parent, inside the cluster's mutex


def drop_parent(node, local, name, log):
    """Parent <name> deleted from <node>, unless a running build uses it (False then). A build names its parent in
    run.json before it looks whether the file is there (jobs.name_parent), and both that and this are done under the
    cluster's mutex: so either the build is seen here, or it finds the file gone and downloads it. An `rm` that outlives
    its time limit on the other node may still delete the file later: the build then fails without being recorded
    (pipeline.build), as `rm` leaves a file whole or gone, never in part."""
    with cluster.mutex() as section:
        if any(e.get("parent") == name for e in cluster.run_entries()):
            return False
        section.check(PARENT_RM)
        remove_file(node, local, name, log, timeout=PARENT_RM)
    return True


def remove_file(node, local, name, log, to_bin=False, timeout=300):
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
        pve.run(pve.node_ssh(node, f"root@{node}", shlex.join(["rm", "-f", f"{image_dir(name)}/{name}"])),
                timeout=timeout)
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


def manifests_behind(manifests=None):
    """{recipe: (the build state.json records, the build of this node's newest manifest of it, 0 with none)} for each
    recipe with a good build this node has no manifest of. state.json is the cluster's, the same on every node; a
    manifest is this node's own copy, pushed by whichever node was the runner then (sync_manifests). So a node that
    was away while another built, and is the runner now, doesn't know that build: its newest is an older one. For
    such a recipe distribute() prunes no image and launch.target_image() names the one a guest already runs, so none
    is refreshed down, until the manifests are here (copied from a node that has them) or this node has built the
    recipe itself.
    None when state.json can't be read: every recipe then counts as behind. Fails closed: a wrong "behind" only
    delays a prune or a refresh, and says so (behind_warning). <manifests>: newest_manifests(), if the caller has
    it. A record without a build number (from before it was kept) says nothing: the lifecycle then still places an
    image with no manifest here by its file's build number (distribute's age)."""
    try:
        state = common.load_json(config.STATE)
    except (OSError, ValueError):
        return None
    if manifests is None:
        manifests = newest_manifests(None)
    recorded = {}
    for rec in state.values():
        if isinstance(rec, dict) and isinstance(rec.get("recipe"), str) and isinstance(rec.get("build"), int):
            rn = rec["recipe"].partition("/")[0]
            recorded[rn] = max(recorded.get(rn, 0), rec["build"])
    out = {}
    for rn, build in sorted(recorded.items()):
        known = max((image_key(m["file"])[2] for m in manifests.get(rn) or []), default=0)
        if build > known:
            out[rn] = (build, known)
    return out


def removed_recipes(tree, behind):
    """The recipes among manifests_behind()'s answer <behind> that are gone from <tree> (no recipe file, and no launch
    template names one) and have no manifest here: a pipeline removed since, whose record stays in state.json. Such a
    recipe can't be built again, so by itself it would count as behind for good."""
    named = set(tree["recipes"]) | {lt["recipe"] for lt in tree["launch-templates"].values()}
    return {rn for rn, (_, known) in (behind or {}).items() if not known and rn not in named}


def is_behind(behind, rn):
    """Whether recipe <rn> counts as behind, by manifests_behind()'s answer <behind> (None: every recipe does)."""
    return behind is None or rn in behind


def behind_text(behind, rn=None):
    """What manifests_behind()'s answer <behind> (not {}) says, about recipe <rn> or about all of them."""
    if behind is None:
        return f"state.json can't be read ({config.STATE}), so this node can't tell whether its manifests are complete"

    def one(r):
        build, known = behind[r]
        return (f"{r} (state.json records build {build}, "
                + (f"the newest manifest here is build {known})" if known else "no manifest of it is here)"))
    return "this node's manifests are behind for " + (one(rn) if rn else ", ".join(one(r) for r in sorted(behind)))


def behind_warning(behind, log, now=None, guests=()):
    """This node's manifests are behind (manifests_behind() gave <behind>, not {}), so images are kept and guests
    left alone: a ⚠️ at most once a day (schedule.daily_warn), on top of each run's log lines. <guests>: the launch
    templates a refresh left alone for it, which has a daily key of its own: a distribute that ran first that day
    (it names no guest) doesn't keep the guests' names out of the alerts."""
    here, lib = pve.here(), os.path.join(config.LIB, "images")
    if behind is None:
        why, until, whose = "", "Until it can", "any recipe"
        fix = "Once it reads again the next run goes on by itself"
        kept = "no guest of it is refreshed unless its launch template pins an image"
    else:
        why = (": another node built since, while this one was away or couldn't be reached, or the manifests were "
               "removed here")
        until, whose = "Until they are here", "such a recipe"
        kept = ("no guest of it gets a newer image unless its launch template pins one (its settings and secrets are "
                "still kept up, but a swap needs the manifest of the image it runs)")
        fix = (f"Copy the manifests from a node that has them (on {here}: `rsync -a --ignore-existing "
               f"root@NODE:{lib}/ {lib}/`), or build the recipe again here. One removed from the tree can't be built: "
               "if no node has its manifests, delete its images on every node and any manifest of it here, once no "
               "guest runs one")
    schedule.daily_warn("lifecycle", "lifecycle:behind" + (":guests" if guests else ""), now or times.utc_now(),
                        f":warning: lifecycle on {here}: {behind_text(behind)}{why}. {until} no image of {whose} "
                        f"is pruned on any node, no baseline is removed, and {kept}"
                        + (f"; guests not refreshed while it's behind: {', '.join(guests)}" if guests else "")
                        + f". {fix}",
                        types.SimpleNamespace(line=log))


# Images checked against their manifest's sha512 in this refresh run (refresh_all clears it), by (node, file, sha512):
# a run that refreshes several guests from one image hashes it once per node.
_VERIFIED = set()


class Unreadable(RuntimeError):
    """verify_image couldn't read the file to hash it (an SSH failure, a timeout): a temporary problem, retried, not
    held as a refused image is."""


def published_sha512(name):
    """The sha512 this node's manifest of image <name> records, or None: no manifest of it here, or none recorded."""
    m = next((m for ms in newest_manifests(None).values() for m in ms if m.get("file") == name), {})
    sha = str(m.get("sha512", ""))
    return sha if re.fullmatch(r"[0-9a-f]{128}", sha) else None


def verify_image(node, name):
    """Raise RuntimeError unless image <name> in <node>'s storage is the file its manifest records (sha512), or
    Unreadable if it can't be hashed now. A guest is only ever made or refreshed from a published image: a file of that
    name that pvebakery didn't publish (planted in the storage, a pin with no manifest, a copy gone bad) is refused,
    not imported. The check and the import both go by file name, and a run hashes each image once per node, so a file
    replaced on that node between the check and a later import in the same run, by anyone who can write the storage,
    isn't hashed again."""
    want = published_sha512(name)
    if not want:
        raise RuntimeError(f"{name}: no manifest of a published image records its sha512; not using it")
    key = (node, name, want)
    if key in _VERIFIED:
        return
    path = os.path.join(image_dir(name), name)
    try:
        got = common.sha512(path) if node == pve.here() else pve.run_on(node, ["sha512sum", path], 1800).split()[0]
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, IndexError) as e:
        raise Unreadable(f"{name} on {node}: can't read it to check ({type(e).__name__})") from None
    if got != want:
        fix = (f"Delete that file on {node}: the next distribute copies the published one there again"
               if node != pve.here() else
               "This is the runner's own copy, the one every node's is copied from: rebuild the image, or copy a good "
               "one back from another node and check its sha512 against the manifest")
        raise RuntimeError(f"{name} on {node}: sha512 {got[:12]}… isn't its manifest's {want[:12]}…; "
                           f"not using it. {fix}")
    _VERIFIED.add(key)


def manifest_file(m):
    """Where manifest <m> is, in LIB on every node (sync_manifests copies them)."""
    return os.path.join(config.LIB, "images", m["recipe"], f"{m['version']}-{m['build']}.json")


def baseline_file(m):
    """Where image <m>'s baseline is kept (LIB/baselines/), whether or not it's there."""
    return os.path.join(config.LIB, "baselines", m["image"] + ".files.gz")


def image_kind(f, m):
    """vm or lxc: image <f>'s manifest <m> says, else its extension."""
    return m.get("kind") or ("lxc" if f.endswith(LXC_EXT) else "vm")


def hook_argv(hook, fields):
    """<hook>'s words with each {field} of <fields> filled in (the config check allows only those)."""
    return [re.sub(r"{([a-z]+)}", lambda x: fields.get(x.group(1), x.group(0)), a) for a in hook]


def unarchivable(m):
    """Why no run can archive the image of manifest <m> until someone acts (no manifest, or its baseline gone from the
    runner), else None. Such an image doesn't hold back its recipe's newer ones (distribute): waiting for it could be
    forever, with storage growing by each build. Any other reason does, until the archive takes it."""
    if m is None:
        return "no manifest on the runner records it, so it can't be archived (or restored)"
    bl = baseline_file(m)
    if m.get("baseline") and not os.path.exists(bl):
        return f"its baseline isn't in {os.path.dirname(bl)}, so it couldn't be restored"
    return None


def archive_image(f, m, n, local, deadline, log):
    """hooks.archive given image <f> (manifest <m>): on the runner if it holds the image (in its storage, or in its
    recycle bin), else on node <n>, whose lifecycle is pruning it and so holds it. Returns None once the hook exited
    0, else why not: the caller then keeps the image on every node, and the next run tries again. Fails closed: no
    manifest, no baseline on the runner (when the manifest records one) or none copied to <n>, no time left, a timeout
    or any exit but 0 is "not archived", never "archived"."""
    why = unarchivable(m)
    if why:
        return why
    if time.monotonic() > deadline:
        return f"the step's {DISTRIBUTE_BUDGET} s are used up"
    stored = os.path.join(image_dir(f), f)
    binned = os.path.join(recycle.BIN, f)
    where, path = ((local, stored) if os.path.exists(stored) else (local, binned) if os.path.exists(binned)
                   else (n, stored))
    bl = baseline_file(m)
    if m.get("baseline"):
        # The runner keeps it until the archive has taken the image; a node may have removed its copy, so one archived
        # from a node gets the runner's first, checked against the manifest (else the hook could exit 0 without it)
        if where != local:
            try:
                pve.run(pve.node_ssh(where, f"root@{where}", shlex.join(["mkdir", "-p", os.path.dirname(bl)])),
                        timeout=min(300, copy_time(deadline)))
                put_file(where, bl, bl, "sha256", m["baseline"].get("sha256", ""), os.path.basename(bl), deadline)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, OSError) as e:
                return f"its baseline couldn't be copied to {where} ({type(e).__name__}), so it couldn't be restored"
            if time.monotonic() > deadline:   # the copy used it up: no hook past the step's budget
                return f"the step's {DISTRIBUTE_BUDGET} s are used up"
    fields = {"image": f, "path": path, "kind": image_kind(f, m), "manifest": manifest_file(m), "baseline": bl}
    # Under coreutils' timeout on that node, which signals the hook's whole process group (TERM, then KILL 15 s on):
    # Python's own timeout kills only its child (the hook, or the ssh client, whose remote command would run on), and a
    # backup client the hook started would then race the next run's retry of the same image. A process that leaves the
    # group (setsid, a daemon) isn't reached: the hook must not leave one running (docs/config.md).
    t = int(copy_time(deadline))
    try:
        r = launch.node_run(where, ["timeout", "-k", "15", str(t), *hook_argv(ARCHIVE_HOOK, fields)], t + 30)
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"hooks.archive on {where}: {type(e).__name__}"
    # timeout's 124: TERM sent at <t>. Its KILL 15 s on reaches timeout itself too (the whole group): -9 here, 137 from
    # a shell. Over ssh that's the ssh client's 255, which a lost connection gives too, so it stays an exit
    if r.returncode != 0:
        why = " ".join(common.tail(r.stderr or r.stdout or "", 2).split())[-300:]
        return f"hooks.archive on {where}" + (
            f": timed out after {t} s (or exited {r.returncode})" if r.returncode in (124, 137, -9)   # or its own
            else f" exited {r.returncode}") + (f": {why}" if why else "")
    out = common.tail(r.stdout, 1).strip()
    log(f"lifecycle: {f} archived from {where}" + (f": {out[-300:]}" if out else ""))
    return None


def archive_warning(failed, log, now=None):
    """Images kept because hooks.archive didn't take them: a ⚠️ at most once a day (schedule.daily_warn), on top of
    each node's log line; every run tries them again. It names <failed>'s first: the caller puts one the hook was
    tried for before those that wait for it, and before the unarchivable."""
    first = next(iter(failed))
    schedule.daily_warn("lifecycle", "lifecycle:archive", now or times.utc_now(),
                        f":warning: lifecycle: {len(failed)} image(s) not archived, so kept on every node, the next "
                        f"run trying again: {first}: {failed[first]}", types.SimpleNamespace(line=log))


def restore_image(name, log=print):
    """`pvebakery restore-image <name>`: an image the lifecycle archived (hooks.archive), fetched back by
    hooks.restore into this node's storage, with its baseline. Each is written to a .part file first and checked
    against the image's manifest (the image's sha512, the baseline's sha256); a mismatch, a missing file or a failed
    hook deletes the .part files and restores nothing. Returns the exit status (2: not something it can restore)."""
    def fail(text, code=1):
        print(f"{config.LOG_PREFIX}: restore-image: {text}", file=sys.stderr)
        return code
    if not IMAGE_RE.fullmatch(name):
        return fail(f"{name!r} isn't an image's file name (<prefix>-<recipe>-<version>-<build>.qcow2 or .tar.zst)", 2)
    if not RESTORE_HOOK:
        return fail("hooks.restore isn't set in the site config; nothing to restore from", 2)
    m = next((m for ms in newest_manifests(None).values() for m in ms if m.get("file") == name), None)
    if not m or not re.fullmatch(r"[0-9a-f]{128}", str(m.get("sha512", ""))):
        return fail(f"no manifest of a published image records {name}'s sha512; not restoring it")
    dst = os.path.join(image_dir(name), name)
    if os.path.exists(dst):
        log(f"restore-image: {name} is in {config.STORAGE} on {pve.here()} already; nothing restored")
        return 0
    if name in recycle.in_bin():
        log(f"restore-image: {name} is in the recycle bin on {pve.here()}: pin it in a launch template, and the next "
            "distribute takes it out; nothing restored")
        return 0
    base = m.get("baseline") or {}
    bdst = baseline_file(m)
    have_baseline = not base or (os.path.exists(bdst) and common.digest(bdst, "sha256") == base.get("sha256"))
    part, bpart = dst + ".part", bdst + ".part"

    def clean():
        for p in (part, bpart):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
    try:
        free, kept = pve.free_gib(pve.here()), room.reserved_gib(pve.here())
        if free < config.MIN_FREE_GIB + kept + m.get("size", 0) / 2**30:
            return fail(f"only {free:.1f} GiB free in {config.STORAGE}"
                        f"{f', {kept} of it kept for running builds' if kept else ''}; {name} not restored")
        os.makedirs(os.path.dirname(bdst), exist_ok=True)
        clean()   # a .part left by an earlier restore that was stopped
        fields = {"image": name, "dest": part, "baseline": bpart, "kind": image_kind(name, m),
                  "manifest": manifest_file(m)}
        r = launch.node_run(pve.here(), hook_argv(RESTORE_HOOK, fields), RESTORE_TIMEOUT)
        if r.returncode != 0:
            why = " ".join(common.tail(r.stderr or r.stdout or "", 2).split())[-300:]
            return fail(f"hooks.restore exited {r.returncode}" + (f": {why}" if why else "") + f"; {name} not restored")
        if not os.path.isfile(part):
            return fail(f"hooks.restore exited 0 but wrote no {part}; {name} not restored")
        got = common.sha512(part)
        if got != m["sha512"]:
            return fail(f"the image hooks.restore wrote has sha512 {got[:12]}…, not its manifest's "
                        f"{m['sha512'][:12]}…; {name} not restored")
        if not have_baseline:
            if not os.path.isfile(bpart):
                return fail(f"hooks.restore exited 0 but wrote no baseline {bpart}; {name} not restored")
            bgot = common.digest(bpart, "sha256")
            if bgot != base.get("sha256"):
                return fail(f"the baseline hooks.restore wrote has sha256 {bgot[:12]}…, not its manifest's "
                            f"{str(base.get('sha256'))[:12]}…; {name} not restored")
            os.replace(bpart, bdst)
        os.replace(part, dst)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as e:
        return fail(f"{type(e).__name__}: {e}; {name} not restored")
    finally:
        clean()
    log(f"restore-image: {name} restored into {config.STORAGE} on {pve.here()}, its sha512 checked against its "
        f"manifest. Pin it in a launch template (pin: {name}) before the next distribute, which then copies it to "
        "every node; unpinned, the lifecycle deletes it again (it's still in the archive)")
    return 0


DEFAULT_KEEP = 5   # lifecycle.keep when no distribution file sets it


def lifecycle_keep(tree):
    """The newest builds each node keeps per recipe and per parent (of a parent no recipe names, none that cache()
    recorded): the smallest lifecycle.keep any distribution file sets, else DEFAULT_KEEP."""
    given = [d["lifecycle"]["keep"] for d in tree["distribution"].values()
            if isinstance(d.get("lifecycle"), dict) and d["lifecycle"].get("keep") is not None]
    return min(given) if given else DEFAULT_KEEP


def recipe_keep(tree, rn):
    """The newest builds of recipe <rn> each node keeps: its pipeline's own lifecycle.keep (0: the pipeline only
    tests, and its builds aren't published at all), else lifecycle_keep's."""
    for p in tree["pipelines"].values():
        own = (p.get("lifecycle") or {}).get("keep")
        if own is not None and p["recipe"].partition("/")[0] == rn:
            return own
    return lifecycle_keep(tree)


def is_published(m):
    """Whether manifest <m>'s image was stored: not for a build of a pipeline that keeps none (recipe_keep 0), whose
    manifest is only its record. One from before the key was."""
    return m.get("published", True) is not False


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


def held_warning(held_on, log, now=None):
    """While the guests' images can't all be read the prune is held everywhere and storage grows by each build: a
    ⚠️ at most once a day (schedule.daily_warn), on top of each node's log line. Not an age limit: an image a guest
    on an offline node runs is the one it would be remade from, so it stays however long the node is gone."""
    total = sum(held_on.values())
    schedule.daily_warn("lifecycle", "lifecycle:held", now or times.utc_now(),
                        f":warning: lifecycle: {total} image(s) beyond the newest lifecycle.keep kept on "
                        f"{', '.join(f'{n} ({c})' for n, c in sorted(held_on.items()))}: the guests' images can't "
                        f"all be read (a node with one of our guests offline, or pvesh failing), so nothing of ours "
                        f"is pruned and storage grows by each build until they can", types.SimpleNamespace(line=log))


def unbin_pins(tree, log=print):
    """Each image a launch template pins that's in this node's recycle bin, back into its storage (distribute; and
    a refresh first, so a guest on this node can use it at once). Never raises: a failure is a log line, and two
    files of that name that differ, with neither known to be right, a ⚠️ a day as well."""
    try:
        binned = recycle.in_bin()
        pinned = sorted(f for f in recycle.pins(tree) if f in binned)
        recorded = {m["file"]: m.get("sha512") for ms in newest_manifests(tree).values() for m in ms} if pinned else {}
    except OSError as e:
        log(f"lifecycle: no pinned image taken out of the recycle bin on {pve.here()}: {type(e).__name__}: {e}")
        return
    for f in pinned:
        try:
            if not recycle.take_out(f, image_dir(f), log, recorded.get(f)) and f in recycle.in_bin():
                schedule.daily_warn("lifecycle", f"lifecycle:bin:{f}", times.utc_now(),
                                    f":warning: lifecycle: {f}, which a launch template pins, is in the storage of "
                                    f"{pve.here()} and in its recycle bin ({recycle.BIN}), and the two differ: guests "
                                    "are made from the storage's. Delete the wrong one; each refresh and distribute "
                                    "compares them until then", types.SimpleNamespace(line=log))
        except OSError as e:
            log(f"lifecycle: {f} not taken out of the recycle bin on {pve.here()}: {type(e).__name__}: {e}")


def need_room(n, m):
    """Raises RuntimeError unless <n> has room in STORAGE for a copy of manifest <m>'s image, beside what running
    builds keep there (room.py)."""
    free, kept = pve.free_gib(n), room.reserved_gib(n)
    if free < config.MIN_FREE_GIB + kept + m["size"] / 2**30:
        raise RuntimeError(f"only {free:.1f} GiB free in {config.STORAGE}"
                           f"{f', {kept} of it kept for running builds' if kept else ''}; {m['file']} not copied")


def copy_out(m, log=print):
    """The image of manifest <m>, just published here, with its baseline and manifest, to every other online node, and
    nothing else: what a build does in distribute()'s place once this node isn't the runner, or its tree doesn't pass.
    Nothing is pruned: this node may lack the manifests of what a new runner has built since, which is for the runner
    to judge (manifests_behind). Returns the number of nodes that failed."""
    local, name = pve.here(), m["file"]
    try:
        nodes, _ = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        log(f"distribute: can't list the cluster's nodes: FAILED: {type(e).__name__}: {e}")
        return 1
    deadline = time.monotonic() + DISTRIBUTE_BUDGET
    ok, fails = [], 0
    for n in nodes:
        try:
            if n != local and is_published(m):
                if name not in pve.cached_files(n, "import") | pve.cached_files(n, "vztmpl"):
                    need_room(n, m)
                    copy_image(n, os.path.join(image_dir(name), name), m["sha512"], log, deadline)
                sync_baselines(n, local, {name: m}, log, deadline=deadline)   # no <running>: it removes none
            sync_manifests(n, local, log, deadline)
            ok.append(n)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                TypeError, OSError) as e:
            detail = getattr(e, "stderr", None) or str(e)
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", "replace")
            log(f"distribute: {n}: FAILED: {type(e).__name__}: {' '.join(str(detail).split())[-300:]}")
            fails += 1
    if is_published(m):
        log(f"{config.LOG_PREFIX}: {m['image']} on {', '.join(ok) or 'no node'}")
    return fails


def distribute(tree, log=print):
    """Every node online: the newest images of every recipe, as many as recipe_keep says (copied if missing, sha512
    checked), older ones of ours deleted unless pinned or a guest still runs them (the runner's go into the
    recycle bin, recycle.py), and none of a recipe this node's manifests are behind for (manifests_behind: no baseline
    is removed anywhere then either, and that recipe's record isn't written; one removed from <tree> with no manifest
    here counts as behind only while a node still has an image of it or a guest runs one);
    parent builds beyond the newest KEEP deleted, and every build cache() recorded (cached_parent_files) of a parent
    no recipe in <tree> names (parentdefs.named_parents). With hooks.archive set, a recipe image is deleted on any node
    only once the hook has taken it (archive_image), each recipe's oldest first; until then it's kept everywhere.
    Returns the number of failures; one node failing doesn't stop the others. Also writes each recipe's current and
    previous manifests to the cluster filesystem (no record for a recipe that keeps none, or whose newest
    build wasn't published).
    Safe to repeat (a caller may run it on every apply; a build runs it
    after publishing)."""
    # A distribution file holds only the lifecycle: every image goes to every online node's <STORAGE>:import (VM)
    # or :vztmpl (LXC).
    keep = lifecycle_keep(tree)   # the parents'; a recipe's images go by recipe_keep
    # A parent no recipe names any more keeps no build cache() recorded: cache() fetches it again if a recipe names it
    # later. Only the files parents.json records (a build there when cache() ran is recorded too, however it got
    # there): one of the same name it never recorded is only trimmed to the newest `keep`, as before. A build may run
    # beside this (a refresh distributes too), so a parent one uses stays (drop_parent). Images, baselines, manifests
    # and .part files are safe by the library lock: a build publishes under it, and until then has only its staging.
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
    published = {rn: [m for m in ms if is_published(m)] for rn, ms in manifests.items()}
    created = {m["file"]: times.time_key(m.get("created")) for ms in manifests.values() for m in ms}
    # Each recipe's known builds, (build number, when built): where age() places a file with no manifest here
    known = {}
    for ms in manifests.values():
        for m in ms:
            k = image_key(m["file"])
            known.setdefault(k[0], []).append((k[2], created[m["file"]]))
    # A recipe another runner has built since this node last got its manifests (or all of them, None, when state.json
    # can't say): this node's "newest" isn't, so nothing of that recipe is pruned, and no baseline removed, anywhere.
    behind = manifests_behind(manifests)
    # A launch template's pin (a rollback through a PR) is kept, and copied, however old it is.
    pins = recycle.pins(tree)
    # The recycle bin, before `wanted` is read: a pinned image in it comes back out (and so is copied out again),
    # then the bin's expired images go. A failure never stops the distribute: the next apply tries again.
    days = recycle.days_of(tree)
    unbin_pins(tree, log)
    try:
        recycle.expire(days, log, pinned=pins)
    except OSError as e:
        log(f"lifecycle: the recycle bin on {local} not expired: {type(e).__name__}: {e}")
    wanted = {m["file"]: m for rn, ms in published.items() for m in ms[:recipe_keep(tree, rn)]
              if os.path.exists(os.path.join(image_dir(m["file"]), m["file"]))}
    for ms in manifests.values():
        for m in ms:
            if m["file"] in pins and os.path.exists(os.path.join(image_dir(m["file"]), m["file"])):
                wanted[m["file"]] = m
    # An image a guest still runs is never pruned, however old: a guest left on it (a refresh held after a failure,
    # a template moved to another recipe) keeps its image to be remade from. None: the guests' images can't all be
    # read, so no recipe image beyond its recipe_keep is pruned anywhere until they can.
    running = running_images()

    errors = (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
              TypeError, OSError)

    def ours(n):
        return pve.cached_files(n, "import") | pve.cached_files(n, "vztmpl")

    def still_there(gone):
        """The recipes among <gone> (removed_recipes) that a node online still has an image of, or a guest runs one
        of: another node may have the manifests, and a baseline kept for them. All of <gone> when a node can't be
        listed. An offline node's baselines aren't touched, and its images count once it's back. With the guests
        unlisted (<running> None) only the images count: no image or baseline is removed in such a run anyway."""
        files = {f"{image}{ext}" for image in running or () for ext in (".qcow2", LXC_EXT)}
        for n in nodes:
            try:
                files |= ours(n)
            except errors:
                return gone
        return gone & {image_key(f)[0] for f in files if image_key(f)}

    gone = removed_recipes(tree, behind)
    if gone:   # its state.json record stays: a recipe added again goes on from its build number (pipeline.next_build)
        gone -= still_there(gone)
        behind = {rn: b for rn, b in behind.items() if rn not in gone}
    told = set()   # (node, line): prune runs again after a copy; each line once per node
    by_file = {m["file"]: m for ms in manifests.values() for m in ms}
    archived = {}   # file -> None once hooks.archive took it this run, else why not (tried once per run)
    waiting = {}   # with hooks.archive: recipe -> {file to archive: a node pruning it}, over every node
    cleared = set()   # unnamed parents whose recorded builds are being deleted: one line each, not one per node
    held_on = {}   # node -> images held past keep because the guests' images can't be read

    def tell(n, line):
        if (n, line) not in told:
            told.add((n, line))
            log(line)

    def in_use(f):
        return f.removesuffix(LXC_EXT).removesuffix(".qcow2") in running

    def beyond_keep(have):
        """{recipe: its images among <have> beyond its newest recipe_keep, but those the runner still wants or a
        launch template pins (with or without a manifest here), oldest first}. No recipe this node's manifests are
        behind for: prune() says so."""
        mine = {}
        for f in have:
            k = image_key(f)
            if k:
                mine.setdefault(k[0], []).append(f)
        return {r: [f for f in reversed(sorted(files, key=age, reverse=True)[recipe_keep(tree, r):])
                    if f not in wanted and f not in pins]
                for r, files in sorted(mine.items()) if not is_behind(behind, r)}

    def age(f):
        """Sorts oldest built first: by the manifest's time, then the build number. A file with no manifest here (an
        orphan, or a build another runner made while this node was away) is unknown, not the oldest: it goes by its
        build number, which only ever grows per recipe, so just after the newest known build with a lower one, and
        before every known build when there's none."""
        r, _, build = image_key(f)
        if f in created:
            return created[f], build
        return max((t for b, t in known.get(r, ()) if b < build), default=times.OLDEST), build

    def find_waiting():
        """Fills <waiting> before the first node's prune, which may hold a newer image than another node's. A node
        that can't be listed is left out, as an offline one is: its own prune reports it."""
        for n in nodes:
            try:
                have = ours(n)
            except errors:
                continue
            for r, files in beyond_keep(have).items():
                for f in files:
                    if not in_use(f):
                        waiting.setdefault(r, {}).setdefault(f, n)

    def archive(f, n):
        """hooks.archive given <f>, which <n> is pruning, after every older image of its recipe that waits on any
        node: a store that orders its snapshots by when they were made then has them in build order. Returns None once
        archived, else why not. An older one that isn't archived holds <f> back until the next run (never deletes it),
        unless it's unarchivable."""
        files = waiting.setdefault(image_key(f)[0], {})
        files.setdefault(f, n)
        blocker = None
        for g in sorted(files, key=age):
            if g not in archived:
                archived[g] = unarchivable(by_file.get(g)) or (
                    f"{blocker}, which is older, has to be archived first" if blocker else
                    archive_image(g, by_file.get(g), files[g], local, deadline, log))
            if g == f:
                break
            if archived[g] is not None and not blocker and not unarchivable(by_file.get(g)):
                blocker = g
        return archived[f]

    def prune(n):
        """Lifecycle on <n>: per recipe the newest recipe_keep builds (never one the runner still wants, nor one a guest
        still runs), and the newest `keep` builds of each parent; of a parent no recipe names, none that cache()
        recorded."""
        have = ours(n)
        held = []
        for r in sorted({image_key(f)[0] for f in have if image_key(f)}) if behind != {} else []:
            if is_behind(behind, r):
                tell(n, f"lifecycle: {r}'s images on {n} not pruned: {behind_text(behind, r if behind else None)}")
        for files in beyond_keep(have).values():
            for f in files:
                if running is None:
                    held.append(f)
                    continue
                if in_use(f):
                    tell(n, f"lifecycle: {f} kept on {n}: a guest still runs it")
                    continue
                if ARCHIVE_HOOK:   # deleted anywhere only once the archive has it
                    why = archive(f, n)
                    if why is not None:
                        tell(n, f"lifecycle: {f} kept on {n}: not archived ({why}); the next run tries again")
                        continue
                remove_file(n, local, f, log, to_bin=days > 0)
        if held:   # one line per node, not one per file
            held_on[n] = max(held_on.get(n, 0), len(held))
            tell(n, f"lifecycle: {n}: {len(held)} image(s) beyond the newest lifecycle.keep kept: the guests' "
                 "images can't be read")
        for p in parentdefs.BUILTIN.values():
            # Newest first by the version in the name, in Debian's order (13.10-1 after 13.9-1), not the name's
            builds = (f for f in have if p.file_re.fullmatch(f))
            for i, f in enumerate(sorted(builds, key=lambda f: upstream.vkey(p.file_re.fullmatch(f).group(1)),
                                         reverse=True)):
                unnamed = p.name not in named and f in downloaded
                if unnamed and i < keep and p.name not in cleared:
                    cleared.add(p.name)
                    log(f"lifecycle: {p.name}: no recipe names it, so every build cache() recorded is cleared")
                if (i >= keep or unnamed) and not drop_parent(n, local, f, log):
                    tell(n, f"lifecycle: {f} kept on {n}: a running build uses it")

    def failed(n, e):
        detail = getattr(e, "stderr", None) or str(e)
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        log(f"distribute: {n}: FAILED: {type(e).__name__}: {' '.join(str(detail).split())[-300:]}")

    deadline = time.monotonic() + DISTRIBUTE_BUDGET
    fails, failed_nodes = 0, []
    runner_synced = False
    unseen = list(offline)   # nodes that may hold an image not in `holding`
    holding = set()   # with hooks.archive: the files on each node this run went through, once pruned
    if ARCHIVE_HOOK and running is not None:   # None: nothing is pruned, so nothing archived
        find_waiting()
    for n in nodes:
        if time.monotonic() < deadline:   # inside the step's budget too; the next apply catches up
            launch.prune_journals(n, log)   # exported journals after 90 days; never fails the node
        try:   # prune first, so a node short of space makes room before anything is copied to it
            prune(n)
        except errors as e:
            failed(n, e)
            fails += 1
            failed_nodes.append(n)
            unseen.append(n)
            continue
        try:
            have = ours(n)
            copied = False
            for f, m in sorted(wanted.items()):
                if f in have or n == local:   # the runner holds every published image already
                    continue
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the step's {DISTRIBUTE_BUDGET} s are used up; {f} waits for the next apply")
                need_room(n, m)
                copy_image(n, os.path.join(image_dir(f), f), m["sha512"], log, deadline)
                copied = True
            if copied:
                prune(n)
            if ARCHIVE_HOOK:
                holding |= ours(n) if copied else have
            # An image kept because the archive didn't take it keeps its baseline too, for the archive's next try
            if n == local:   # after every node's prune (below): a later node's archive copies the runner's baseline
                runner_synced = True
            else:
                unarchived = {f: by_file[f] for f, why in archived.items() if why is not None and f in by_file}
                sync_baselines(n, local, {**wanted, **unarchived}, log, running, manifests, deadline,
                               # this node may be the runner next; behind: it may hold one this node doesn't know
                               clear=not (ARCHIVE_HOOK and unseen) and behind == {})
            sync_manifests(n, local, log, deadline)
        except errors as e:
            failed(n, e)
            fails += 1
            failed_nodes.append(n)
            unseen.append(n)
    # The runner's clean-up, once no node's archive can still need a baseline it would remove. A node may hold an image
    # this one no longer has, and its archive copies the baseline from here: so with an archive the baseline of every
    # image on any node stays, and nothing goes in a run where a node was offline or failed. Nor while this node's
    # manifests are behind: as on the other nodes, above.
    if runner_synced and not (ARCHIVE_HOOK and unseen) and behind == {}:
        try:
            unarchived = {f: by_file[f] for f, why in archived.items() if why is not None and f in by_file}
            held = {f: by_file[f] for f in holding if f in by_file}
            sync_baselines(local, local, {**wanted, **unarchived, **held}, log, running, manifests, deadline)
        except errors as e:
            failed(local, e)
            fails += 1
            if local not in failed_nodes:
                failed_nodes.append(local)
    for rn, ms in published.items():
        if is_behind(behind, rn):   # its newest here isn't the newest: the record stays as its runner wrote it
            continue
        record = os.path.join(CLUSTER_RECORDS, f"{rn}.json")
        # None either while a recipe that publishes again waits for its build: its last published image was pruned
        if not recipe_keep(tree, rn) or (manifests[rn] and not is_published(manifests[rn][0])):
            try:
                os.remove(record)
            except FileNotFoundError:
                pass
            except OSError as e:   # as below
                log(f"distribute: {record} not removed ({e})")
        elif ms:
            try:
                common.write_json(record,
                           {"current": ms[0], "previous": ms[1] if len(ms) > 1 else None})
            except OSError as e:   # /etc/pve read-only without quorum: the next apply writes it
                log(f"distribute: {record} not written ({e})")
    if held_on:
        held_warning(held_on, log)
    if behind != {}:
        behind_warning(behind, log)
    not_archived = {f: archived[f] for f in sorted(archived, key=lambda f: bool(unarchivable(by_file.get(f))))
                    if archived[f] is not None}   # else in the order tried
    if not_archived:
        archive_warning(not_archived, log)
    # Only the nodes whose distribution went through (a failed one may lack the image)
    ok = [n for n in nodes if n not in failed_nodes]
    for rn, ms in published.items():
        if ms and is_published(manifests[rn][0]) and recipe_keep(tree, rn) and not is_behind(behind, rn):
            log(f"{config.LOG_PREFIX}: {ms[0]['image']} on {', '.join(ok) or 'no node'}"
                + (f" ({', '.join(failed_nodes)} failed)" if failed_nodes else ""))
    return fails
