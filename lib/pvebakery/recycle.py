"""The recycle bin: images the lifecycle prunes on the runner, held there for lifecycle.recycleDays (default
DAYS_DEFAULT) before they're deleted for good, like a cloud's recycle bin for deregistered machine images.

A pruned image can't be rebuilt as it was (every build upgrades its packages), so the runner's copy, the one every
node's comes from, goes into BIN (on STORAGE's dataset, outside what Proxmox lists, so the move is a rename) instead
of being deleted. Other nodes delete theirs: distribute copies an image back to them if it's needed again. A launch
template that pins an image in the bin takes it out (take_out, in distribute), and the next distribute copies it to
every node: pinning is the way back. The bin is emptied oldest first when the runner needs room (make_room) for a
build or a parent download, but for what's pinned: a build does it before it holds the library lock, so beside a
refresh or a distribute that takes a pinned image out; each node's own bin is expired only when it is the runner."""

import os
import re
import subprocess
import time

from pvebakery import common, config, pve

DAYS_DEFAULT = 7   # lifecycle.recycleDays when no distribution file sets it
BIN = config.env("RECYCLE", config.STORE + "/recycle")
# An image of ours, as the lifecycle prunes them (never a parent: those are downloaded again)
NAME_RE = re.compile(re.escape(config.IMAGE_PREFIX) + r"-[a-z0-9][a-z0-9.-]*\.(qcow2|tar\.zst)")


def days_of(tree):
    """The smallest lifecycle.recycleDays set in any distribution file, else DAYS_DEFAULT; 0: no bin."""
    sets = [d["lifecycle"]["recycleDays"] for d in tree["distribution"].values()
            if isinstance(d.get("lifecycle"), dict) and "recycleDays" in d["lifecycle"]]
    return min(sets) if sets else DAYS_DEFAULT


def pins(tree):
    """The images the launch templates of <tree> pin."""
    return {lt["pin"] for lt in tree["launch-templates"].values() if lt.get("pin")}


def in_bin():
    """{file: when it went into the bin (epoch seconds)} for every image in the bin on this node."""
    try:
        names = os.listdir(BIN)
    except FileNotFoundError:
        return {}
    out = {}
    for f in names:
        if NAME_RE.fullmatch(f):
            try:
                out[f] = os.stat(os.path.join(BIN, f)).st_mtime
            except FileNotFoundError:   # gone since the listing
                continue
    return out


def put(path, log):
    """The image at <path> (this node's STORAGE) into the bin, stamped now (its mtime) for the expiry."""
    name = os.path.basename(path)
    os.makedirs(BIN, mode=0o700, exist_ok=True)
    os.utime(path)   # before the move: in the bin with its old time, a build's make_room would take it first
    os.replace(path, os.path.join(BIN, name))
    log(f"lifecycle: {name} moved to the recycle bin on {pve.here()}")


def take_out(name, dst_dir, log, sha512=None):
    """<name> from the bin back into <dst_dir> (its STORAGE directory); True if it was there. <sha512>: its manifest's,
    None when none records one. With a file of that name in <dst_dir> already (copied there while another node was the
    runner), the bin's copy is only deleted if the two are the same file, or if the one there is the manifest's; if the
    bin's is the manifest's, it replaces the one there; else both stay, and False."""
    src = os.path.join(BIN, name)
    if not NAME_RE.fullmatch(name) or not os.path.exists(src):
        return False
    dst = os.path.join(dst_dir, name)
    if os.path.exists(dst):
        there, binned = common.sha512(dst), common.sha512(src)
        if there in (binned, sha512):
            os.remove(src)
        elif binned == sha512:
            os.replace(src, dst)
        else:
            log(f"lifecycle: {name} left in the recycle bin on {pve.here()}: storage has another file of that name "
                f"(sha512 {there[:12]}…, the bin's {binned[:12]}…), and "
                + (f"neither is its manifest's ({sha512[:12]}…)" if sha512 else "no manifest says which is right"))
            return False
    else:
        os.replace(src, dst)
    log(f"lifecycle: {name} taken out of the recycle bin on {pve.here()} (a launch template pins it)")
    return True


def expire(days, log, now=None, pinned=()):
    """Delete for good each image in the bin for longer than <days> (all of them at 0), but none of <pinned> (pins):
    one still there couldn't be taken out, which the next distribute or refresh tries again."""
    now = time.time() if now is None else now
    for f, at in sorted(in_bin().items()):
        if now - at >= days * 86400 and f not in pinned:
            try:
                os.remove(os.path.join(BIN, f))
            except FileNotFoundError:   # a build beside this needed the room (make_room)
                continue
            log(f"lifecycle: {f} deleted for good from the recycle bin on {pve.here()} (after {days} days)")


def size_gib(pinned=()):
    """What deleting the whole bin but <pinned> would free, in GiB. Best effort, never raises."""
    total = 0
    try:
        for f in in_bin().keys() - set(pinned):
            total += os.stat(os.path.join(BIN, f)).st_blocks * 512
    except OSError:   # one went meanwhile
        pass
    return total / 2**30


def make_room(node, gib, log, pinned=()):
    """When <node> is this one and has under <gib> GiB free in STORAGE, delete the bin's images, oldest first, until it
    has (or the bin is empty), but none of <pinned> (pins): the next refresh or distribute takes those out. Free
    space is read once and each deleted file's blocks added to it: ZFS frees an unlinked file's space only at its next
    transaction group, so reading it again at once would empty the whole bin.
    Returns that estimate of the free GiB once any went, else 0: the caller checks max(it, what STORAGE says).
    Best effort, never raises."""
    if node != pve.here():
        return 0
    try:
        bin_ = sorted(((f, at) for f, at in in_bin().items() if f not in pinned), key=lambda x: x[1])
        if not bin_:
            return 0
        free = pve.free_gib(node)
        went = False
        for f, _ in bin_:
            if free >= gib:
                break
            path = os.path.join(BIN, f)
            try:
                size = os.stat(path).st_blocks * 512 / 2**30
                os.remove(path)
            except FileNotFoundError:   # taken out or deleted by a distribute beside this
                continue
            free += size
            went = True
            log(f"lifecycle: {f} deleted early from the recycle bin on {node}: {gib} GiB needed free")
        return free if went else 0
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        log(f"lifecycle: the recycle bin on {node} not emptied for room: {type(e).__name__}: {e}")
        return 0
