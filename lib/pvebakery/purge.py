"""`pvebakery purge [--storage] [--state] [--yes]`: what pvebakery made beside its software, removed once it's no
longer wanted (`install.sh --uninstall` removes the software itself). As root, on any node, with no tree.

--storage: the Proxmox storage STORAGE (`pvesh delete /storage/<id>`), then on each online node the dataset DATASET
with everything in it (`zfs destroy -r`): the images and cached parents in store, lib's manifests and baselines, log's
build logs. Refused while any guest's config, on any node, names `<STORAGE>:` anywhere (a disk, a cicustom snippet,
a snapshot's or a pending change's; asked again after the question), or while an image job runs (another node's
run.json, or this node's run.lock).
A node's dataset is destroyed only when it carries `pvebakery storage`'s marker (lib/.initialized), is mounted
where the site config says and holds no dataset but store, lib and log; anything else there is named and left.
Refused when a zfspool storage's pool (storage.disk's, say) is the dataset or inside it, or another storage's path is
inside BASE (one under an older storage.pve_id, say: the guests using it name that ID). An offline or unreachable node
is named, with what to run once it's back.

--state: the cluster's pvebakery state in /etc/pve/priv (state.dir, state.records, secrets.dir and the secret
sources' credentials), once for the cluster; refused while an image job runs. What's in pvebakery's own directory,
/etc/pve/priv/pvebakery (the default for all of them), goes whole. In a directory the site config names elsewhere, which
may hold others' files, only the files pvebakery writes by name go: the state files, the records and the secret
fingerprint key, never a secret (put there by hand, or a host key beside them). What stays is named, and the directory
goes only when that empties it.

Storage first, then state (not after a storage part that was refused, declined or failed). Each part asks first
([y/N]), naming what goes; --yes doesn't ask; with no terminal and no --yes it refuses. Never touched: guests and
their disks (storage.disk), the site config, the tree and the software."""
import contextlib
import fcntl
import os
import re
import shlex
import shutil
import subprocess
import sys

from pvebakery import common, config, distribution, guest, jobs, nodeinstall, pve, sourcesetup, storage

GUEST_CONF_DIRS = ("qemu-server", "lxc")   # under /etc/pve/nodes/<node>/: each guest's <vmid>.conf
NODE_TIMEOUT = 300   # seconds for a node's check or its destroy
DECLINED = 4   # a part's answer was no: nothing removed (purge_cluster's exit 0)

# On each online node (locally, or over node_ssh with the script on stdin), before anything is removed: one line,
# "absent", "other: <why>" or "ours <image files>".
PROBE_SCRIPT = r"""set -uo pipefail
D=%(dataset)s B=%(base)s
if ! zfs list -H -o name "$D" >/dev/null 2>&1; then echo absent; exit 0; fi
if [[ $(zfs get -H -o value mounted "$D") != yes || $(zfs get -H -o value mountpoint "$D") != "$B" ]]; then
  echo "other: it isn't mounted at $B"; exit 0
fi
if [[ ! -e $B/lib/%(ready)s ]]; then echo "other: $B/lib has no %(ready)s (not set up by pvebakery storage)"; exit 0; fi
if ! names=$(zfs list -H -r -o name -t filesystem,volume "$D"); then
  echo "other: its datasets can't be listed"; exit 0
fi
extra=$(printf '%%s\n' "$names" | grep -vxF -e "$D" -e "$D/store" -e "$D/lib" -e "$D/log" || true)
if [[ -n $extra ]]; then echo "other: it holds datasets pvebakery storage doesn't make:" $extra; exit 0; fi
echo "ours $(find "$B/store/import" "$B/store/template/cache" -maxdepth 1 -type f 2>/dev/null | wc -l)"
"""
# The same checks again, right before the destroy: "gone" when there's nothing left to destroy.
DESTROY_SCRIPT = r"""set -euo pipefail
D=%(dataset)s B=%(base)s
if ! zfs list -H -o name "$D" >/dev/null 2>&1; then echo gone; exit 0; fi
if [[ $(zfs get -H -o value mounted "$D") != yes || $(zfs get -H -o value mountpoint "$D") != "$B" ||
      ! -e $B/lib/%(ready)s ]]; then
  echo "$D is no longer mounted at $B with $B/lib/%(ready)s; left" >&2
  exit 1
fi
names=$(zfs list -H -r -o name -t filesystem,volume "$D")   # set -e: a failed listing destroys nothing
if printf '%%s\n' "$names" | grep -qvxF -e "$D" -e "$D/store" -e "$D/lib" -e "$D/log"; then
  echo "$D now holds datasets pvebakery storage doesn't make; left" >&2
  exit 1
fi
zfs destroy -r "$D"
echo destroyed
"""


def say(line):
    print(f"{config.LOG_PREFIX}: purge: {line}", file=sys.stderr)


def job_running():
    """Why not now: an image job runs on another node (its run.json, jobs.other_job) or here (this node's run.lock
    held); None when none does. The lock is only tested, never kept: a destroy needs the dataset it's in unused."""
    other = jobs.other_job()
    if other:
        every = jobs.running()   # several: all of them, wherever they run
        return (f"an image job runs on {other}" if len(every) < 2 else
                f"image jobs run: {', '.join(f'{what} {how}' for what, how in every.items())}")
    try:
        fd = os.open(os.path.join(config.LIB, "run.lock"), os.O_RDONLY)
    except FileNotFoundError:   # no job has run here, or the dataset isn't mounted
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return f"an image job runs here ({jobs.lock_holder()})"
    finally:
        os.close(fd)
    return None


def storage_users():
    """The VMIDs of the guests on any node (an offline node's too: every config is in /etc/pve) whose config names
    <STORAGE>: anywhere. Raises OSError when the configs can't be read."""
    uses = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(config.STORAGE) + ":")
    found = set()
    for node in os.listdir(pve.PVE_NODES):
        for kind in GUEST_CONF_DIRS:
            d = os.path.join(pve.PVE_NODES, node, kind)
            if not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                if not re.fullmatch(r"[0-9]+\.conf", f):
                    continue
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                    if uses.search(fh.read()):
                        found.add(int(f[:-5]))
    return sorted(found)


def guests_using_it():
    """Why --storage is refused: guests that name the storage, or their configs can't be read. None when none does."""
    try:
        users = storage_users()
    except OSError as e:
        return f"the guests' configs in {pve.PVE_NODES} can't be read ({e})"
    if not users:
        return None
    return (f"guest(s) {', '.join(map(str, users))} name {config.STORAGE}: in their config (a disk, a cicustom "
            "snippet, a snapshot's): remove that, or the guests, first")


def on_node(node, script):
    """<script> run by bash as root on <node> (here, or over the cluster's root SSH): (exit, stdout, stderr)."""
    script %= {"dataset": shlex.quote(config.DATASET), "base": shlex.quote(config.BASE), "ready": storage.READY}
    cmd = f"timeout {NODE_TIMEOUT} bash -s"
    argv = ["bash", "-c", cmd] if node == pve.here() else pve.node_ssh(node, f"root@{node}", cmd)
    try:
        p = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=NODE_TIMEOUT + 30)
    except subprocess.TimeoutExpired:
        return 124, "", f"no answer after {NODE_TIMEOUT} s"
    return p.returncode, p.stdout.strip(), " ".join(p.stderr.split())[-300:]


def again(node):
    return (f"once it's back, run pvebakery purge --storage again (or, on {node}, zfs destroy -r "
            f"{shlex.quote(config.DATASET)})")


def purge_storage(yes):
    """--storage. 0 when it's done (an offline or unreachable node named, with what to run there), 1 when it was
    refused, a node's dataset was left or anything failed, DECLINED when the answer was no."""
    why = guests_using_it()
    if why:
        say(f"--storage refused: {why}")
        return 1
    try:
        online, offline = pve.online_nodes()
        storages = pve.pvesh_json("get", "/storage")
        entry = next((s for s in storages if s.get("storage") == config.STORAGE), None)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        say(f"--storage: can't read the cluster's nodes or storages ({type(e).__name__}: {e})")
        return 1
    disks = [s.get("storage") for s in storages if s.get("type") == "zfspool"
             and (s.get("pool") == config.DATASET or str(s.get("pool", "")).startswith(config.DATASET + "/"))]
    if disks:
        say(f"--storage refused: {config.DATASET} holds the pool of storage(s) {', '.join(map(str, disks))}: guest "
            "disks, never pvebakery's; nothing removed")
        return 1
    within = [f"{s.get('storage')} ({s['path']})" for s in storages if s.get("storage") != config.STORAGE
              and s.get("path") and inside(os.path.normpath(s["path"]), config.BASE)]
    if within:
        say(f"--storage refused: other storage(s) are inside {config.BASE}: {', '.join(within)}: what they hold would "
            "go with it; once no guest uses them, remove them first (pvesh delete /storage/<ID>, which deletes no "
            "file); nothing removed")
        return 1
    if entry and (entry.get("type"), entry.get("path")) != ("dir", config.STORE):
        say(f"--storage refused: the {config.STORAGE} storage isn't the dir storage at {config.STORE} (type "
            f"{entry.get('type')}, path {entry.get('path')}): not pvebakery's; nothing removed")
        return 1
    rows, ours, skipped, left = [], {}, [], []
    for n in online:
        rc, out, err = on_node(n, PROBE_SCRIPT)
        if rc == 0 and out.startswith("ours "):
            ours[n] = out.split()[1]
            rows.append(f"{n}: {config.DATASET}, with {ours[n]} image file(s) (built images and cached parents) and "
                        "the build logs")
        elif rc == 0 and out == "absent":
            rows.append(f"{n}: no {config.DATASET}: nothing to destroy")
        elif rc == 0 and out.startswith("other: "):
            left.append(n)
            rows.append(f"{n}: {config.DATASET} left alone: {out.removeprefix('other: ')}")
        else:
            skipped.append(n)
            rows.append(f"{n}: unreachable ({err or f'exit {rc}'}): skipped")
    rows += [f"{n}: offline: skipped" for n in offline]
    skipped += offline
    print(f"pvebakery purge --storage (this node is {pve.here()}):")
    print(f"  the Proxmox storage {config.STORAGE} (dir {config.STORE}), cluster-wide: "
          + ("remove" if entry else "not there"))
    for r in rows:
        print(f"  {r}")
    if entry or ours:
        what = [f"the {config.STORAGE} storage"] if entry else []
        if ours:
            what.append(f"{config.DATASET} on " + ", ".join(f"{n} ({k} image file(s))" for n, k in ours.items()))
        if not yes and not nodeinstall.confirm(f"Remove {' and '.join(what)}?"):
            say("--storage: nothing removed")
            return DECLINED
        why = job_running() or guests_using_it()   # again: either may have changed while the question waited
        if why:
            say(f"--storage refused: {why}; nothing removed")
            return 1
        if entry:
            try:
                pve.pvesh("delete", f"/storage/{config.STORAGE}")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                detail = " ".join(str(getattr(e, "stderr", None) or e).split())[-300:]
                say(f"--storage: removing the {config.STORAGE} storage FAILED ({detail}); no dataset destroyed")
                return 1
            print(f"{config.STORAGE} storage removed")
        for n in ours:
            rc, out, err = on_node(n, DESTROY_SCRIPT)
            if rc == 0:
                print(f"{n}: {config.DATASET} " + ("destroyed" if out == "destroyed" else "already gone"))
            else:
                left.append(n)
                say(f"--storage: {n}: destroying {config.DATASET} FAILED ({err or f'exit {rc}'})")
    for n in skipped:
        say(f"--storage: {n} not reached: {again(n)}")
    if left:
        say(f"--storage: {config.DATASET} left on {', '.join(left)} (above)")
        return 1
    return 0


# The files in state.dir (config.CLUSTER_LIB's comment); each may also have a cut-off write's <name>.new beside it.
STATE_FILES = ("state.json", "parents.json", "guests.json", "daily.json", "run.json", "waiting.json", "backoff.json",
               "testsecret-refs.json", "holds.json", "idle.json")


def state_files(d):
    """The state files in <d>, by name: in state.dir pvebakery writes over whatever has one."""
    return [f for name in STATE_FILES for f in (name, name + ".new") if os.path.isfile(os.path.join(d, f))]


def is_record(path):
    """Whether <path> is a recipe's record as `distribute` writes it: {"current": {…}, "previous": {…} or null}. A
    file that can't be read or parsed isn't: it stays."""
    try:
        rec = common.load_json(path)
    except (OSError, ValueError, RecursionError):
        return False
    return set(rec) == {"current", "previous"} and isinstance(rec["current"], dict)


def record_files(d):
    """The recipes' records in <d>, and the secret fingerprint key pvebakery keeps under it."""
    key = os.path.join("sources", ".fingerprint-key")
    return [f for f in sorted(os.listdir(d)) if f.endswith((".json", ".json.new"))
            and os.path.isfile(os.path.join(d, f)) and is_record(os.path.join(d, f))
            ] + ([key] if os.path.isfile(os.path.join(d, key)) else [])


# What each is, where it is, and which files in it are pvebakery's when it isn't in own_dir()
STATE_PARTS = (("the image library's state", lambda: config.CLUSTER_LIB, state_files),
               ("the records", lambda: distribution.CLUSTER_RECORDS, record_files),
               ("the secrets guests were given", lambda: guest.SECRETS_DIR, lambda d: []),
               ("the secret sources' credentials", lambda: sourcesetup.SOURCES_DIR, lambda d: []))
# Never removed, nor anything holding them: Proxmox's own private files and the guests' configs. Nothing else in
# /etc/pve either, unless it's below /etc/pve/priv/.
KEEP_OUT = ("/etc/pve/priv", "/etc/pve/nodes", "/etc/pve/local")
PVE_DIR, PRIV_DIR = "/etc/pve", "/etc/pve/priv"


def inside(path, top):
    return path == top or path.startswith(top.rstrip("/") + "/")


def own_dir():
    """pvebakery's own directory, /etc/pve/priv/pvebakery: the one its sources/ is in, which no site config sets. By its
    name everything in it is pvebakery's. Only sources/ itself if a test's $PVEBAKERY_SOURCES_DIR is in no such one."""
    sources = os.path.normpath(os.path.abspath(sourcesetup.SOURCES_DIR))
    top = os.path.dirname(sources)
    return top if os.path.basename(top) == "pvebakery" else sources


def some(names, most=10):
    names = sorted(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def purge_state(yes):
    """--state. 0 when it's done or there's nothing to remove (files that aren't pvebakery's left and named), 1 when it
    was refused or failed, DECLINED when the answer was no."""
    parts = [(what, os.path.normpath(os.path.abspath(get())), files) for what, get, files in STATE_PARTS]
    site = tuple(os.path.normpath(os.path.abspath(p)) for p in (config.CONFIG_FILE, config.TREE) if p)
    bad = [p for _, p, _ in parts
           if any(inside(k, p) for k in KEEP_OUT + site) or any(inside(p, k) for k in site)
           or inside(p, PVE_DIR) and not (inside(p, PRIV_DIR) and p != PRIV_DIR)]
    if bad:
        say(f"--state refused: {', '.join(sorted(set(bad)))} holds or is part of what it never removes (Proxmox's "
            "own files in /etc/pve, the site config or the tree): check state.dir, state.records and secrets.dir in "
            "the site config")
        return 1
    parts = [part for part in parts if os.path.lexists(part[1])]
    own = own_dir()
    whole = {p for _, p, _ in parts if inside(p, own)}
    tops = sorted(p for p in whole if not any(inside(p, q) and p != q for q in whole))
    shared = {}   # a directory elsewhere: {its path: the files in it to remove}, a deeper one first
    try:
        for _, p, files in sorted(parts, key=lambda part: part[1], reverse=True):
            if p not in whole:
                shared.setdefault(p, []).extend(files(p) if os.path.isdir(p) else [])
    except OSError as e:
        say(f"--state refused: {e.filename} can't be read ({e}); nothing removed")
        return 1
    if not tops and not any(shared.values()):
        print("pvebakery purge --state: nothing to remove")
        for d in shared:
            left_in(d)
        return 0
    print("pvebakery purge --state, for the whole cluster:")
    for t in tops:
        print(f"  {t}: " + ", ".join(what for what, p, _ in parts if inside(p, t)))
    for d, files in shared.items():
        print(f"  {d} ({', '.join(what for what, p, _ in parts if p == d)}): only what pvebakery wrote by name: "
              + (some(files) if files else "nothing"))
    what = tops + [f"pvebakery's files in {d}" for d, files in shared.items() if files]
    question = f"Remove {', '.join(what)}" + (", the secret sources' credentials in it included?"
                                              if os.path.lexists(sourcesetup.SOURCES_DIR) else "?")
    if not yes and not nodeinstall.confirm(question):
        say("--state: nothing removed")
        return DECLINED
    why = job_running()
    if why:
        say(f"--state refused: {why}; nothing removed")
        return 1
    failed = False
    for t in tops:
        failed |= not removed(t)
    for d, files in shared.items():
        for f in files:
            failed |= not removed(os.path.join(d, f))
        for empty in ([os.path.join(d, "sources")] if any(os.path.dirname(f) for f in files) else []) + [d]:
            with contextlib.suppress(OSError):   # not empty (named next), or a link or a mount point: it stays
                os.rmdir(empty)
        left_in(d)
    return 1 if failed else 0


def removed(path):
    """<path> removed, a directory with all in it (a link: only the link). False, said, when it can't be."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as e:   # /etc/pve is read-only without quorum
        say(f"--state: removing {path} FAILED ({e})")
        return False
    print(f"{path} removed")
    return True


def left_in(d):
    """Says what <d>, a directory outside own_dir(), still holds; nothing when it's gone."""
    if not os.path.lexists(d):
        return
    try:
        names = os.listdir(d)
    except OSError:
        names = []
    print(f"{d} left" + (f": it still holds {some(names)}" if names else "")
          + " (not removed: maybe not only pvebakery's; delete what you no longer need)")


def purge_cluster(do_storage=False, do_state=False, yes=False, interactive=None):
    """`pvebakery purge`: --storage, then --state. 0 when each part asked for is done (or the answer was no), 1 when
    one was refused or failed, 2 for a wrong call."""
    if not do_storage and not do_state:
        say("say what goes: --storage, --state or both")
        return 2
    if not nodeinstall.is_root():
        say("needs root (the cluster's root SSH, /etc/pve/priv)")
        return 1
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not yes and not interactive:
        say("no terminal to ask: nothing removed (--yes removes without asking)")
        return 1
    why = job_running()
    if why:
        say(f"refused: {why}; nothing removed")
        return 1
    if do_storage:
        rc = purge_storage(yes)
        if rc and do_state:
            say("--state not done: the storage part didn't finish (above); --state on its own removes it anyway")
        if rc:
            return 0 if rc == DECLINED else rc
    if do_state:
        rc = purge_state(yes)
        return 0 if rc == DECLINED else rc
    return 0
