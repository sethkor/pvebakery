"""`pvebakery install-nodes`: this node's release onto the cluster's other nodes, over the cluster's root SSH (pinned
host keys, as `distribute` uses), so a release is installed once rather than by hand on every node (install.sh runs it
after installing here). Given node names, only those, without asking (the weekly summary names one this way when it's
on another release). With --uninstall (install.sh --uninstall), uninstall_nodes runs each node's own installed
install.sh --uninstall --this-node instead.

Each online node's release is read first; a node with none or an older one is offered, a node on this release or a
newer one (a downgrade is a rollback, not an install: --rollback X.Y.Z, in install_nodes) is left alone, and an
offline or unreachable node is skipped and named. For each node accepted, one at a time: this release, as a tar
stream with its sha256, is checked again on that node before anything there runs, then that copy's install.sh
--this-node installs it, with the site config this run read (--config or $PVEBAKERY_CONFIG, as an absolute path)
unless it's a default path, which that node finds by itself, so its units name the same config. A path outside
/etc/pve must be there on that node too. A node that fails doesn't stop the rest; the exit is 1 if any failed."""
import hashlib
import io
import os
import shlex
import subprocess
import sys
import tarfile

from pvebakery import config, pve

# Where install.sh puts releases (tests: under DESTDIR)
INSTALL_LIB = config.env("INSTALL_LIB", "/usr/local/lib/pvebakery")
# The oldest release --rollback goes back to: earlier ones' install.sh has no --this-node (install.sh's floor too)
ROLLBACK_FLOOR = (0, 3, 0)
RELEASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # this copy: bin/, lib/ …
FILES = ("bin", "lib", "install.sh", "VERSION", "LICENSE", "NOTICE", "README.md", "docs", "examples")


def release(where=None):
    """The release in <where> (default RELEASE, this copy) from its VERSION file, the one sent: "unknown" when it
    can't be read."""
    try:
        with open(os.path.join(where or RELEASE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def vkey(v):
    """X.Y.Z as a tuple to compare, None for anything else ("none", "unknown")."""
    parts = v.split(".")
    return tuple(int(p) for p in parts) if len(parts) == 3 and all(p.isdigit() for p in parts) else None


def probe(node):
    """<node>'s installed release ("none" when it has none), or None when it can't be reached."""
    cmd = f"cat {shlex.quote(INSTALL_LIB + '/current/VERSION')} 2>/dev/null || echo none"
    try:
        p = subprocess.run(pve.node_ssh(node, f"root@{node}", cmd), input="", capture_output=True, text=True,
                           timeout=30)   # an empty stdin: never the caller's
    except subprocess.TimeoutExpired:
        return None
    return p.stdout.strip() or "none" if p.returncode == 0 else None


def tarball(version, where=None):
    """The release in <where> (default RELEASE, this copy) as an uncompressed tar, every file root's, under
    pvebakery-v<version>/, as the release tarball unpacks; compiled caches left out."""
    buf = io.BytesIO()

    def own(ti):
        if "__pycache__" in ti.name.split("/"):
            return None
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        return ti
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for f in FILES:
            src = os.path.join(where or RELEASE, f)
            if os.path.lexists(src):
                t.add(src, arcname=f"pvebakery-v{version}/{f}", filter=own)
    return buf.getvalue()


def remote_install(node, version, data, with_op=False):
    """Run this release's install.sh --this-node on <node> from <data>, checked against its sha256 there first.
    Returns (ok, output)."""
    sha = hashlib.sha256(data).hexdigest()
    conf = config.CONFIG_FILE
    env = "" if not conf or config.is_default(conf) else f"PVEBAKERY_CONFIG={shlex.quote(os.path.abspath(conf))} "
    script = ("set -e; t=$(mktemp -d); trap 'rm -rf \"$t\"' EXIT; cat > \"$t/r.tar\"; "
              f"echo \"{sha}  $t/r.tar\" | sha256sum -c --quiet; tar -xf \"$t/r.tar\" -C \"$t\"; "
              f"{env}\"$t/pvebakery-v{version}/install.sh\" --this-node{' --with-op' if with_op else ''}")
    try:
        p = subprocess.run(pve.node_ssh(node, f"root@{node}", script), input=data, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=900)
    except subprocess.TimeoutExpired:
        return False, ("no answer after 15 minutes: its install.sh may still be running; check its "
                       f"{INSTALL_LIB}/current before installing again")
    return p.returncode == 0, p.stdout.decode(errors="replace")


NO_UNINSTALL = 3   # remote_uninstall's exit when the node's install.sh has no --uninstall


def remote_uninstall(node):
    """Run <node>'s own installed install.sh --uninstall --this-node. One without --uninstall (an older release's, or
    none: 0.2.0 and earlier didn't keep install.sh) isn't run: the exit is NO_UNINSTALL. Returns (returncode,
    output)."""
    f = shlex.quote(INSTALL_LIB + '/current/install.sh')
    script = (f"if [ -f {f} ] && grep -q -- '--uninstall)' {f}; then bash {f} --uninstall --this-node; "
              f"else exit {NO_UNINSTALL}; fi")
    try:
        p = subprocess.run(pve.node_ssh(node, f"root@{node}", script), input=b"", stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=300)
    except subprocess.TimeoutExpired:
        return 1, "no answer after 5 minutes: its install.sh --uninstall may still be running"
    return p.returncode, p.stdout.decode(errors="replace")


def ask(nodes, version, rollback=False):
    what = f"Roll back to pvebakery {version} on" if rollback else f"Install pvebakery {version} on"
    try:
        answer = input(f"{what} {', '.join(nodes)}? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def is_root():
    return os.geteuid() == 0


def install_nodes(all_nodes=False, interactive=None, with_op=False, only=(), rollback=None):
    """Offer this release to the cluster's other nodes (every one with all_nodes, else after asking when there's a
    terminal, else none); with_op: install.sh --with-op on each, and the nodes on this release are offered too, for
    op. <only>: just these nodes, and naming them is the yes (the weekly summary's fix for release skew). 0 when every
    node accepted installed, 1 when any failed, a name isn't another node of the cluster, or the cluster can't be
    read.
    rollback=X.Y.Z (install.sh --rollback): that release, from INSTALL_LIB, is offered instead to the nodes on a newer
    one, and installed there by its own install.sh, as any release is; a node with none or an older one is left
    alone."""
    if not is_root():
        print(f"{config.LOG_PREFIX}: install-nodes needs root (the cluster's root SSH)", file=sys.stderr)
        return 1
    where = None
    if rollback is not None:
        if with_op:
            print(f"{config.LOG_PREFIX}: install-nodes: --with-op doesn't go with --rollback", file=sys.stderr)
            return 1
        where = os.path.join(INSTALL_LIB, rollback)
        if vkey(rollback) is None or release(where) != rollback:
            print(f"{config.LOG_PREFIX}: pvebakery {rollback} isn't in {INSTALL_LIB}: nothing to roll back to",
                  file=sys.stderr)
            return 1
        if vkey(rollback) < ROLLBACK_FLOOR:   # install.sh refuses it too
            print(f"{config.LOG_PREFIX}: pvebakery {rollback} is older than 0.3.0, the oldest --rollback goes back "
                  "to: docs/install.md, \"Rolling back\", has the steps by hand", file=sys.stderr)
            return 1
    version = release(where)
    if vkey(version) is None:
        print(f"{config.LOG_PREFIX}: this copy's release is {version!r}, not X.Y.Z: install-nodes runs from an "
              "installed release", file=sys.stderr)
        return 1
    # What to run again, for a node skipped or failed
    again = f"{os.path.join(RELEASE, 'install.sh')} --rollback {version}" if rollback else "pvebakery install-nodes"
    me = pve.here()
    try:
        online, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
        print(f"{config.LOG_PREFIX}: can't list the cluster's nodes (pvesh get /nodes): {e}", file=sys.stderr)
        return 1
    unknown = sorted(set(only) - (set(online) | set(offline)) | ({me} & set(only)))
    if unknown:
        print(f"{config.LOG_PREFIX}: not another node of this cluster: {', '.join(unknown)} (this one is {me}: "
              "install.sh installs here)", file=sys.stderr)
        return 1
    rows, offer = [], []
    for node in online:
        if node == me or only and node not in only:
            continue
        have = probe(node)
        if have is None:
            rows.append((node, "unreachable", "skipped: no root SSH to it"))
        elif have == "none" and rollback:
            rows.append((node, "not installed", "left alone"))
        elif have == "none":
            rows.append((node, "not installed", "install"))
            offer.append(node)
        elif vkey(have) is not None and vkey(have) < vkey(version) and rollback:
            rows.append((node, have, "left alone: older than this release"))
        elif vkey(have) is not None and vkey(have) < vkey(version):
            rows.append((node, have, "upgrade"))
            offer.append(node)
        elif have == version and with_op:
            rows.append((node, have, "up to date: install.sh --with-op, for op"))
            offer.append(node)
        elif have == version:
            rows.append((node, have, "up to date"))
        elif vkey(have) is None:
            rows.append((node, have[:15], "left alone: its current release isn't X.Y.Z; check it"))
        elif rollback:
            rows.append((node, have, "roll back"))
            offer.append(node)
        else:
            rows.append((node, have, "left alone: not older than this release"))
    gone = (f"skipped: once it's back, run {again} again" if rollback
            else "skipped: run install-nodes again once it's back")
    rows += [(node, "offline", gone) for node in offline
             if node != me and (not only or node in only)]
    if not rows:
        print(f"{config.LOG_PREFIX}: no other nodes in the cluster")
        return 0
    print(f"Other nodes in the cluster, rolling back to {version} (this one is {me}):" if rollback
          else f"Other nodes in the cluster (this one, {me}, has {version}):")
    width = max(len(r[0]) for r in rows)
    for node, have, what in rows:
        print(f"  {node:<{width}}  {have:<15} {what}")
    if not offer:
        return 0
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not all_nodes and not only and not (interactive and ask(offer, version, rollback=bool(rollback))):
        how = (again + ("" if interactive else " --all-nodes") + (" --with-op" if with_op else ""))
        print(f"{config.LOG_PREFIX}: not {'rolled back' if rollback else 'installed'} on {', '.join(offer)}: to "
              f"{'roll them back' if rollback else 'install it there'}, run {how}")
        return 0
    data = tarball(version, where)
    failed = []
    for node in offer:
        print(f"== {node}: {'rolling back to' if rollback else 'installing'} pvebakery {version}")
        ok, out = remote_install(node, version, data, with_op)
        # Its install.sh's own lines when it worked (not the what's-next text, which is this node's to say); all of
        # it when it didn't
        for line in (out.splitlines() if not ok else [x for x in out.splitlines() if x.startswith("install.sh:")]):
            print(f"   {node}: {line}")
        if not ok:
            failed.append(node)
    done = [n for n in offer if n not in failed]
    if done:
        print(f"{config.LOG_PREFIX}: rolled back to pvebakery {version} on {', '.join(done)}" if rollback
              else f"{config.LOG_PREFIX}: pvebakery {version} installed on {', '.join(done)}")
    if failed:
        print(f"{config.LOG_PREFIX}: FAILED on {', '.join(failed)} (above): fix it and run {again} again",
              file=sys.stderr)
        return 1
    return 0


def uninstall_nodes(all_nodes=False, interactive=None, only=()):
    """install.sh --uninstall's other nodes: each online node with a release runs its own installed install.sh
    --uninstall --this-node (every one with all_nodes, else after asking when there's a terminal, else none; <only>:
    just these, and naming them is the yes). Its install.sh removes only pvebakery's own files and refuses while a
    pvebakery process runs there. A node whose release has no --uninstall is named, with the steps by hand. 0 when
    every node accepted was uninstalled, 1 when any failed, a name isn't another node of the cluster, or the cluster
    can't be read."""
    if not is_root():
        print(f"{config.LOG_PREFIX}: install-nodes needs root (the cluster's root SSH)", file=sys.stderr)
        return 1
    me = pve.here()
    try:
        online, offline = pve.online_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
        print(f"{config.LOG_PREFIX}: can't list the cluster's nodes (pvesh get /nodes): {e}", file=sys.stderr)
        return 1
    unknown = sorted(set(only) - (set(online) | set(offline)) | ({me} & set(only)))
    if unknown:
        print(f"{config.LOG_PREFIX}: not another node of this cluster: {', '.join(unknown)} (this one is {me}: "
              "install.sh --uninstall uninstalls here)", file=sys.stderr)
        return 1
    again = f"{INSTALL_LIB}/current/install.sh --uninstall --this-node, run on it"
    rows, offer = [], []
    for node in online:
        if node == me or only and node not in only:
            continue
        have = probe(node)
        if have is None:
            rows.append((node, "unreachable", f"skipped: once it's reachable, {again}"))
        elif have == "none":
            rows.append((node, "not installed", "nothing to remove"))
        else:
            rows.append((node, have[:15], "uninstall"))
            offer.append(node)
    rows += [(node, "offline", f"skipped: once it's back, {again}") for node in offline
             if node != me and (not only or node in only)]
    if not rows:
        print(f"{config.LOG_PREFIX}: no other nodes in the cluster")
        return 0
    print(f"Other nodes in the cluster, to uninstall pvebakery from (this one is {me}):")
    width = max(len(r[0]) for r in rows)
    for node, have, what in rows:
        print(f"  {node:<{width}}  {have:<15} {what}")
    if not offer:
        return 0
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not all_nodes and not only and not interactive:
        print(f"{config.LOG_PREFIX}: not uninstalled from {', '.join(offer)} (no terminal to ask, and no "
              f"--all-nodes): to uninstall it there, {again}")
        return 0
    if not all_nodes and not only:
        try:
            answer = input(f"Uninstall pvebakery from {', '.join(offer)}? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            print()
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print(f"{config.LOG_PREFIX}: not uninstalled from {', '.join(offer)}: to uninstall it there, {again}")
            return 0
    failed = []
    for node in offer:
        print(f"== {node}: uninstalling pvebakery")
        rc, out = remote_uninstall(node)
        for line in (out.splitlines() if rc else [x for x in out.splitlines() if x.startswith("install.sh:")]):
            print(f"   {node}: {line}")
        if rc == NO_UNINSTALL:
            print(f"   {node}: its release's install.sh has no --uninstall: remove it there by hand "
                  "(docs/install.md, \"Uninstalling\")")
        if rc:
            failed.append(node)
    done = [n for n in offer if n not in failed]
    if done:
        print(f"{config.LOG_PREFIX}: pvebakery uninstalled from {', '.join(done)}")
    if failed:
        print(f"{config.LOG_PREFIX}: FAILED on {', '.join(failed)} (above): fix it, then {again}", file=sys.stderr)
        return 1
    return 0
