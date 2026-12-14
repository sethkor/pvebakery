"""pvebakery.storage: the pipeline's own storage on every node: its datasets and the Proxmox storage
(setup_storage()), and storage_ready() for every root command.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import os
import shlex
import subprocess
import time

from pvebakery import config, jobs, pve


# ---- the pipeline's own storage --------------------------------------------------------------------------------
# Run by `storage` on every online node, as root (locally, or over node_ssh with the script on stdin). Safe to repeat,
# so a node that was offline is caught up by the next run. Fails (exit 1) if the pool isn't imported or a dataset
# isn't mounted where it should be, before writing anything under BASE. READY in LIB marks a node set up.
READY = ".initialized"
# For every node together: each node only checks (and, the first time, makes) its datasets. A node the budget
# doesn't reach is caught up by the next run.
STORAGE_BUDGET = 300
STORAGE_SCRIPT = r"""set -euo pipefail
D=%(dataset)s B=%(base)s
zfs list -H -o name %(pool)s >/dev/null   # the pool is imported: never the empty mountpoint on the root disk
if ! zfs list -H -o name "$D" >/dev/null 2>&1; then
  zfs create -o quota=%(quota)s -o com.sun:auto-snapshot=false "$D"
  echo "storage: $D created"
fi
for c in store lib log; do
  if ! zfs list -H -o name "$D/$c" >/dev/null 2>&1; then zfs create "$D/$c"; echo "storage: $D/$c created"; fi
done
# Set every time, so a change by hand is put back. Not snapshotted (com.sun:auto-snapshot is what zfs-auto-snapshot
# reads), not replicated or backed up (Proxmox only does that for guests).
zfs set quota=%(quota)s com.sun:auto-snapshot=false "$D"
zfs set primarycache=metadata compression=lz4 recordsize=1M "$D/store"
# The parent too: the lock file below lives in it, never in the pool's root or on the root disk.
for d in "$D" "$D/store" "$D/lib" "$D/log"; do
  m=$B${d#"$D"}
  if [[ $(zfs get -H -o value mounted "$d") != yes || $(zfs get -H -o value mountpoint "$d") != "$m" ]]; then
    echo "storage: $d isn't mounted at $m" >&2
    exit 1
  fi
done
install -d -m 755 "$B/store/import" "$B/store/template/cache" "$B/store/snippets"
# One run at a time per node: a run the runner gave up on (its timeout) may still be going here.
exec 8>"$B/.storage.lock"
if ! flock -n 8; then
  echo "storage: another storage run is still going here; the next run carries on" >&2
  exit 1
fi
touch "$B/lib/%(ready)s"
"""

# Must be mount points before any root command but `storage` runs (storage_ready). Tests set it empty.
MOUNTS = tuple(config.env("MOUNTS", f"{config.STORE} {config.BASE}/lib {config.BASE}/log").split())


def storage_ready():
    """None if this node's three datasets are mounted where they belong and `storage` has set it up (READY); else
    why not. Fails closed: a missing mount would leave LIB, LOGS and IMPORT_DIR as empty directories on the root
    disk, where a build would start from no state and a dry run call everything never built."""
    for m in MOUNTS:
        if not os.path.ismount(m):
            return f"{m} isn't mounted (the {config.DATASET} datasets: `pvebakery storage` makes them)"
    if MOUNTS and not os.path.exists(os.path.join(config.LIB, READY)):
        return f"{config.LIB} has no {READY}: `pvebakery storage` hasn't set this node up yet"
    if MOUNTS and not os.path.exists(os.path.join(config.CLUSTER_LIB, "state.json")):
        return f"{config.CLUSTER_LIB}/state.json missing: `pvebakery storage` hasn't set it up"
    return None


def setup_storage(log=print):
    """Every online node: the datasets (STORAGE_SCRIPT); then the cluster-wide dir storage STORAGE, added once
    (`is_mountpoint yes`: Proxmox treats it as offline on a node where …/store isn't mounted, and never creates its
    directories on the root disk). One node failing doesn't stop the others. The storage entry is only added once
    this node (the runner, which every build uses) has its datasets. Returns (failures, this node ready): a caller
    stops only when this node isn't ready."""
    local = pve.here()
    try:
        nodes, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        log(f"storage: can't list the cluster's nodes ({type(e).__name__}: {e})")
        return 1, False
    for n in offline:
        log(f"storage: {n} offline, skipped (the next run sets it up)")
    script = STORAGE_SCRIPT % {"dataset": shlex.quote(config.DATASET), "base": shlex.quote(config.BASE),
                               "pool": shlex.quote(config.POOL), "quota": config.QUOTA, "ready": READY}
    fails, ready = 0, set()
    deadline = time.monotonic() + STORAGE_BUDGET
    # This node first: everything after it needs it, and it gets the budget's first share.
    for n in sorted(nodes, key=lambda n: n != local):
        left = int(deadline - time.monotonic())
        if left < 60:
            log(f"storage: {n}: FAILED: the step's {STORAGE_BUDGET} s are used up; the next run sets it up")
            fails += 1
            continue
        # timeout(1) on the node itself ends the script and its commands (its whole process group) there, not only
        # this side's ssh; the subprocess limit is only a backstop.
        cmd = f"timeout {left} bash -s"
        argv = ["bash", "-c", cmd] if n == local else pve.node_ssh(n, f"root@{n}", cmd)
        try:
            p = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=left + 30)
        except subprocess.TimeoutExpired:
            log(f"storage: {n}: FAILED: still running after {left} s (the next run carries on)")
            fails += 1
            continue
        for line in (p.stdout + p.stderr).splitlines():
            log(f"storage: {n}: {line.removeprefix('storage: ')}")
        if p.returncode:
            log(f"storage: {n}: FAILED (exit {p.returncode})")
            fails += 1
        if p.returncode == 0:
            ready.add(n)
    if local not in ready:
        log(f"storage: {local} isn't set up; the {config.STORAGE} storage entry waits for the next run")
        return max(fails, 1), False
    if not jobs.cluster_state(log):   # nothing below may run without it (storage_ready fails closed)
        return max(fails, 1), False
    try:
        have = {s["storage"]: s for s in pve.pvesh_json("get", "/storage")}
        if config.STORAGE not in have:
            pve.pvesh("create", "/storage", "--storage", config.STORAGE, "--type", "dir", "--path", config.STORE,
                  "--content", "import,vztmpl,snippets", "--is_mountpoint", "yes", "--shared", "0",
                  "--create-base-path", "0")
            log(f"storage: {config.STORAGE} added (dir {config.STORE}, import,vztmpl,snippets, is_mountpoint)")
        else:
            e = have[config.STORAGE]
            got = (e.get("type"), e.get("path"), sorted(str(e.get("content", "")).split(",")),
                   str(e.get("is_mountpoint", "no")), str(e.get("shared", 0)))
            if got != ("dir", config.STORE, ["import", "snippets", "vztmpl"], "yes", "0"):
                # One made by hand without is_mountpoint would let Proxmox write to the root disk when store isn't
                # mounted: never accepted, never changed here.
                raise RuntimeError(f"{config.STORAGE} exists but isn't the dir storage at {config.STORE} "
                                   f"(import,vztmpl,snippets, is_mountpoint yes, not shared): type {got[0]}, "
                                   f"path {got[1]}, content {','.join(got[2])}, is_mountpoint {got[3]}, "
                                   f"shared {got[4]}; not changed")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError) as e:
        # A command's stderr: its end says what failed. pvebakery's own refusal: whole, its start says what's wrong.
        detail = " ".join(str(getattr(e, "stderr", None) or e).split())
        log(f"storage: the {config.STORAGE} entry: FAILED: {detail[-300:] if getattr(e, 'stderr', None) else detail}")
        fails += 1
        return fails, False
    return fails, True
