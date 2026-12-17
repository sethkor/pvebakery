"""pvebakery.releases: release skew, a node on another pvebakery release than the runner's (one offline during an
install, say). The runner's daily run reads every other node's installed release the way `install-nodes` does (its
probe: `cat current/VERSION` over the cluster's root SSH, host keys pinned by the cluster's ssh_known_hosts) and
records what it found in daily.json; the weekly summary names each node not on the runner's release, and how to fix it.

Read live, not from a file each node writes: a node's own record would go stale when it goes offline, and say what it
had rather than what it has. Without quorum the reads still work (SSH and /etc/pve/nodes are readable), but daily.json
can't be written: the summary then shows the last record that was, with its time. Skew is reported, never acted on:
it doesn't fail the daily run, block a build, or stop a skewed node becoming the runner (runner.check), whose own
daily run then compares the others with its release.

A name used from another of pvebakery's modules is read as that module's attribute (pve.online_nodes,
nodeinstall.probe) at each call, which is where tests patch it.
"""
import subprocess

from pvebakery import nodeinstall, pve, times

OFFLINE, UNREACHABLE, UNREADABLE, NONE = "offline", "unreachable", "unreadable", "none"


def check(now):
    """Every other node's release, for daily.json's "releases": {"at", "release" (this node's, the one running),
    "nodes": {node: X.Y.Z, "none", "offline", "unreachable" or "unreadable"}, "answers": {node: what an unreadable
    one said, shortened}}, or "error" when the nodes can't be listed. Never raises: skew mustn't fail the daily run."""
    rec = {"at": times.stamp(now), "release": nodeinstall.release(), "nodes": {}}
    try:
        online, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError) as e:
        rec["error"] = f"can't list the cluster's nodes (pvesh get /nodes): {type(e).__name__}"
        return rec
    me = pve.here()
    for node in online:
        if node == me:
            continue
        try:
            have = nodeinstall.probe(node)
        except OSError:   # no ssh binary: as unreachable
            have = None
        if have is None:
            rec["nodes"][node] = UNREACHABLE
        elif have == NONE or nodeinstall.vkey(have) is not None:
            rec["nodes"][node] = have
        else:
            rec["nodes"][node] = UNREADABLE
            rec.setdefault("answers", {})[node] = shorten(have)
    for node in offline:
        if node != me:
            rec["nodes"][node] = OFFLINE
    return rec


def shorten(text, n=40):
    """A node's answer for a summary line: its first line, printable characters only, at most <n>."""
    first = (text.splitlines() or [""])[0]
    clean = "".join(c if c.isprintable() else "?" for c in first)
    return clean[:n] + ("…" if len(clean) > n or len(text.splitlines()) > 1 else "")


def summary_lines(rec, mine):
    """The weekly summary's lines for daily.json's "releases" record <rec> (None: never recorded), this runner's
    release being <mine>: one per node not on it, with the fix, or one saying every node is on it."""
    if not rec:
        return ["• pvebakery releases: not checked yet (the daily run on the runner checks them)"]
    when = times.shown_time(rec.get("at"))
    if rec.get("error"):
        return [f"• pvebakery releases: not checked at {when}: {rec['error']}"]
    if nodeinstall.vkey(mine) is None:   # every node would look skewed, and install-nodes refuses to run from it
        return [f"• pvebakery releases: this runner's own release can't be read ({mine!r}): check its "
                f"{nodeinstall.INSTALL_LIB}/current/VERSION"]
    if rec.get("release") != mine:   # the record is another runner's, or from before this node's upgrade
        return [f"• pvebakery releases: last checked at {when} against {rec.get('release')}, not this runner's "
                f"{mine}: the next daily run checks again"]
    lines = []
    for node, have in sorted((rec.get("nodes") or {}).items()):
        if have == mine:
            continue
        if have == OFFLINE:
            what = "unreachable (offline)"
            fix = f"once it's back, pvebakery install-nodes {node}"
        elif have == UNREACHABLE:
            what = "unreachable (online, but no answer over the cluster's root SSH)"
            fix = f"once it answers, pvebakery install-nodes {node}"
        elif have == UNREADABLE:
            what = f"release unreadable ({(rec.get('answers') or {}).get(node, '?')!r})"
            fix = (f"check its {nodeinstall.INSTALL_LIB}/current, then pvebakery install-nodes {node}")
        elif have == NONE:
            what = "not installed"
            fix = f"pvebakery install-nodes {node}"
        elif nodeinstall.vkey(have) > nodeinstall.vkey(mine):   # install-nodes downgrades only with --rollback
            lines.append(f"• pvebakery release skew: {node} on {have}, newer than the runner's {mine} (checked "
                         f"{when}): pvebakery install-nodes {pve.here()}, run on {node}; or, if a rollback missed "
                         f"it, {nodeinstall.INSTALL_LIB}/{have}/install.sh --rollback {mine} --this-node, run on "
                         f"{node}")
            continue
        else:
            what = f"on {have}"
            fix = f"pvebakery install-nodes {node}"
        lines.append(f"• pvebakery release skew: {node} {what}, not the runner's {mine} (checked {when}): {fix}")
    return lines or [f"• pvebakery {mine} on every node (checked {when})"]
