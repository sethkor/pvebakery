"""pvebakery.parents: the parent image cache: every recipe's parent, newest build, on
every online node (cache()).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import http.client
import json
import os
import subprocess
import sys
import time

from pvebakery import common, config, parentdefs, pve, recycle, times, upstream


# ---- the parent image cache ------------------------------------------------------------------------------

def cache_parent(parent, src, node, timeout, freed=None):
    """Make sure <node> holds this build of <parent>; returns 'cached' or 'downloaded'. Raises on failure. <freed>:
    None, empty the recycle bin for room first if it's needed; else a build's space check did, and this is its
    estimate of the free GiB (ZFS may not show the room yet), used as make_room's would be."""
    content = "import" if config.PARENTS[parent] == "vm" else "vztmpl"
    if src["file"] in pve.cached_files(node, content):
        return "cached"
    if pve.download_running(node, src["file"]):
        raise RuntimeError(f"a download of {src['file']} is still running there (an earlier apply's?); the next "
                           "apply checks again")
    if freed is None:
        freed = recycle.make_room(node, config.MIN_FREE_GIB, print)   # this node's bin, oldest first
    free = max(freed, pve.free_gib(node))
    if free < config.MIN_FREE_GIB:
        raise RuntimeError(f"only {free:.1f} GiB free in {config.STORAGE} (needs {config.MIN_FREE_GIB}); not downloading")
    if content == "import":
        # Proxmox checks the checksum and deletes a mismatch. The checksum is from the build's checksum file over
        # HTTPS, which upstream.resolve_parent has checked against its signature by the pinned key where the
        # distribution signs it (Ubuntu's, AlmaLinux's, Rocky Linux's); Debian signs none, so its rests on HTTPS
        # alone. Where the signature is over the image itself (Alpine's), the image is fetched here first and checked
        # against both (upstream.verify_signed_image), so the digest Proxmox checks is one of bytes the key signed.
        p = parentdefs.BUILTIN[parent]
        algo = p.checksum
        if p.signature and p.signs == "image":
            started = time.monotonic()
            try:   # fetched into LIB (the dataset's, there on the runner), not the node's import storage
                upstream.verify_signed_image(p, src, timeout, config.LIB)
            except (OSError, http.client.HTTPException) as e:   # unreachable or slow: an outage, not tampering
                raise RuntimeError(f"{src['file']} couldn't be fetched or stored to check its signature "
                                   f"({type(e).__name__}: {e})") from None
            timeout -= time.monotonic() - started
            if timeout < 60:
                raise RuntimeError(f"{src['file']}: its signature check left under 60 s for the download; the next "
                                   "apply tries again")
        pve.run_task(node, ("create", f"/nodes/{node}/storage/{config.STORAGE}/download-url", "--content", "import",
                        "--filename", src["file"], "--url", src["url"], "--checksum", src[algo],
                        "--checksum-algorithm", algo), timeout)
    else:
        # pveam's way: the node checks the template against its own signed index (pveam update, daily); a build
        # newer than that index fails here and the next apply retries. The LXC recipes use it.
        pve.run_task(node, ("create", f"/nodes/{node}/aplinfo", "--storage", config.STORAGE, "--template", src["file"]), timeout)
    if src["file"] not in pve.cached_files(node, content):
        raise RuntimeError(f"{src['file']} not in {config.STORAGE} on {node} after the download")
    return "downloaded"


def read_record(path):
    """{parent: {"newest": build, "builds": {build: {file, url, <digest>, nodes: {node: first seen}}}}}, <digest> the
    upstream's under its algorithm's name (sha512, or sha256: the parent's descriptor's checksum).

    A record of every build cache() resolved, downloaded or found, not of what's on the nodes now: the lifecycle
    (distribute()) lists each node's storage and prunes from that, so a pruned build's `nodes` here can be stale."""
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        if not isinstance(record, dict) or not all(isinstance(v, dict) and isinstance(v.get("builds"), dict)
                                                   for v in record.values()):
            raise ValueError("not {parent: {newest, builds}}")
        return record
    except FileNotFoundError:
        return {}
    except OSError as e:   # a read error, not a bad file: nothing kept aside or posted (as before)
        print(f"cache: {path} unreadable ({type(e).__name__}: {e}), starting a new one", file=sys.stderr)
        return {}
    except ValueError as e:
        # A corrupt record: kept beside it for a look, and said in Slack once it's moved aside (the next run finds
        # no file and starts quietly). Only the history is lost; the lifecycle prunes from each node's storage, not
        # from this record. Not moved (read-only without quorum): stderr only, so a stuck file posts nothing.
        bad = f"{path}.bad-{times.stamp(times.utc_now(), '%Y%m%dT%H%M%S')}"
        try:
            os.replace(path, bad)
        except OSError:
            bad = None
        print(f"cache: {path} unreadable ({type(e).__name__}: {e}), starting a new one"
              + (f"; the old one is {bad}" if bad else ""), file=sys.stderr)
        if bad:
            common.slack(f":warning: image pipeline cache on {pve.here()}: {os.path.basename(path)} unreadable "
                  f"({type(e).__name__}), started a new one; the old one is kept as {bad}", alert=False)
        return {}


def cache(tree, record_path, now):
    """Every parent a recipe uses, newest build, on every online node. Returns the number of failures.

    Old builds are pruned by distribute()'s lifecycle, which keeps the newest `keep` on each node (the smallest
    lifecycle.keep of the distribution files, else 5): old parents too, VM and LXC alike (each parent's file_re), and
    every build of a parent no recipe names any more. Every recipe's parent (parentdefs.named_parents), whether or
    not a pipeline uses the recipe or is enabled.
    A source that can't be reached keeps what's cached and counts as a failure only if no node has any build."""
    parents = sorted(parentdefs.named_parents(tree))
    record = read_record(record_path)
    try:
        nodes, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        print(f"cache: can't list the cluster's nodes ({type(e).__name__}: {e}); nothing cached", file=sys.stderr)
        return 1
    for n in offline:
        print(f"cache: {n} offline, skipped (the next apply catches it up)")
    deadline = time.monotonic() + config.CACHE_BUDGET
    fails = 0
    for parent in parents:
        prev = record.get(parent) or {"newest": None, "builds": {}}
        try:
            src = upstream.resolve(parent)
        except Exception as e:   # network, parse, a checksum file whose signature doesn't verify: keep what's cached
            have = prev.get("newest")
            why = "unverified" if isinstance(e, upstream.Unverified) else "unreachable"
            print(f"cache: {parent}: source {why} ({type(e).__name__}: {e}); "
                  f"{'keeping ' + have if have else 'nothing cached yet'}", file=sys.stderr)
            fails += 0 if have else 1
            continue
        v = src["version"]
        build = prev["builds"].setdefault(v, {})
        build.update({k: src[k] for k in ("file", "url", *parentdefs.CHECKSUMS) if k in src})
        build.setdefault("nodes", {})
        prev["newest"] = v
        record[parent] = prev
        done, downloaded = [], []
        for n in nodes:
            left = deadline - time.monotonic()
            if left < 60:
                print(f"cache: {parent} {v} on {n}: FAILED: the step's {config.CACHE_BUDGET} s are used up; the next apply "
                      "carries on", file=sys.stderr)
                fails += 1
                continue
            try:
                how = cache_parent(parent, src, n, min(config.DOWNLOAD_TIMEOUT, left))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                    TypeError, AttributeError) as e:   # unexpected JSON from pvesh fails this node only
                detail = (getattr(e, "stderr", None) or getattr(e, "output", None) or str(e))
                detail = " ".join(str(detail).split())[-300:]
                print(f"cache: {parent} {v} on {n}: FAILED: {type(e).__name__}: {detail}", file=sys.stderr)
                fails += 1
                continue
            build["nodes"].setdefault(n, times.stamp(now))
            done.append(n)
            if how == "downloaded":
                downloaded.append(n)
            print(f"cache: {parent} {v} on {n}: {how}")
        # One line per parent for the caller's summary (it can grep `<log_prefix>:`).
        print(f"{config.LOG_PREFIX}: {parent} {v} on {', '.join(done) or 'no node'}"
              + (f" (downloaded on {', '.join(downloaded)})" if downloaded else ""))
    os.makedirs(os.path.dirname(record_path) or ".", exist_ok=True)
    tmp = record_path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, record_path)
    return fails
