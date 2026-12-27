"""pvebakery: an image pipeline for Proxmox VE, on EC2 Image Builder's model.

    pvebakery init [--example NAME] [--as-shipped] [--ignore-legacy] [--no-storage] [--dry-run]
                                                 root, on the node to be the runner, once after install.sh: the site
                                                 config from examples/pvebakery.yaml with this node as runner.node,
                                                 never over one that's there (nor beside the older per-node one
                                                 unless --ignore-legacy); --example: that example's tree, node1 set
                                                 to this node in its launch templates, into an empty tree path
                                                 (--as-shipped: every file of it); then check, storage and cache
                                                 (--no-storage: check only); --dry-run: says what it would write and
                                                 run. A stand-in node it leaves (an example's node2), or this node
                                                 named twice, is a note, to fix by hand
    pvebakery [--root DIR] check                 validate every file of the tree and their references
    pvebakery [--root DIR] sources               resolve every dependency source now (network), as JSON
    pvebakery [--root DIR] run --dry-run [PIPELINE ...]
                                                 what each pipeline would build and why; builds nothing
          [--state FILE] [--sources-file FILE] [--now YYYY-MM-DDTHH:MM[Z]]
    pvebakery storage                            root on the runner node: the pipeline's dataset and storage on every
                                                 online node
    pvebakery cache [--parents FILE]             root on the runner node: every recipe's parent image, newest build, on
                                                 every online node
    pvebakery distribute                         root on the runner node: every published image (the newest per
                                                 recipe, as its distribution keeps) on every online node; old builds
                                                 pruned (the runner's into its recycle bin)
    pvebakery restore-image IMAGE                root on the runner node: an image the lifecycle archived
                                                 (hooks.archive), fetched back by hooks.restore and checked against
                                                 its manifest (sha512), into this node's storage, to pin again
    pvebakery refresh [GUEST ...]                root on the runner node: each enabled launch template's guest onto its
                                                 target image (newest build, or its pin); exit 0, 1 if any
                                                 failed, 3 if none failed but a GUEST named wasn't refreshed
                                                 because its idleCheck said busy (said on stderr)
    pvebakery refresh --force GUEST ...          the same, without asking the guests' idleCheck first
    pvebakery daily                              root on the runner node (its timer): sources, due builds, stale-image
                                                 and unreachable-source warnings, refreshes, each node's release
    pvebakery summary                            the weekly summary (its timer), naming any node on another release
    pvebakery run --due                          root: the enabled pipelines due a build, one per line
    pvebakery run PIPELINE                       root on the runner node: build and test one image now
    pvebakery units DIR                          the systemd units (named for naming.unit_prefix) into DIR
    pvebakery install-nodes [NODE ...] [--all-nodes] [--with-op]
                                                 root: this release onto the cluster's other online nodes that have
                                                 none or an older one, over root SSH, after asking
                                                 (NODE: only those, without asking; --all-nodes: every one, without;
                                                 --with-op: 1Password's op too, on the nodes on this release as
                                                 well); install.sh runs it
    pvebakery purge [--storage] [--state] [--yes]
                                                 root, on any node: --storage: the Proxmox storage, then each
                                                 online node's dataset with every image in it (refused while a
                                                 guest's config names the storage, another storage is inside the
                                                 dataset or an image job runs); --state: /etc/pve/priv/pvebakery,
                                                 the secret sources' credentials too (in a directory set elsewhere,
                                                 only the files pvebakery writes);
                                                 storage first, each after asking ([y/N]; --yes: without)
    pvebakery secret-source test SOURCE REF      root, on each node that can be the runner: read REF from the secret
          [--guest NAME]                         source SOURCE once, as a refresh would, and say how it went, never
                                                 the value (exit 0 ok, 75 temporary, 1 permanent, 2 a
                                                 wrong call)
    pvebakery secret-source set-credential SOURCE [--file NAME]
                                                 root, on any one node: SOURCE's credential, from a prompt that
                                                 doesn't echo or from stdin, into /etc/pve/priv/pvebakery/sources/
                                                 (root-only, every node at once), replacing the old one whole;
                                                 never shown
    pvebakery secret-source check [SOURCE ...] [--ref SOURCE=REF ...] [--guest NAME]
                                                 root: on each node that can be the runner (over root SSH), each
                                                 source's provider CLI and version, whether its credential is
                                                 readable, and a test ref's read; never a value
    pvebakery secrets status [GUEST] [--recorded]
                                                 root: each guest's secrets and whether it has the current value
                                                 (current, changed, removed or unknown), never a value; --recorded
                                                 reads no source
    pvebakery notify [--alert] TEXT              post TEXT as the jobs post theirs (notify.backend; --alert: as an
                                                 alert); exit 0 if it went, else 1. A refresh's re-apply unit runs it
                                                 when the after-readback hook stays busy
    pvebakery --config FILE <command> ...        the site config (default: $PVEBAKERY_CONFIG, else
                                                 /etc/pve/pvebakery/pvebakery.yaml, else the older
                                                 /etc/pvebakery/pvebakery.yaml, the first that's there, else every
                                                 default)
    pvebakery --version                          the release (the VERSION file beside lib/)

The tree is --root (always before the command), else the site config's `tree`. Only the runner node (runner.node or
runner.check in the site config) builds, caches, distributes and refreshes. Needs python3-yaml.
"""
import argparse
import json
import os
import signal
import sys

from pvebakery import (common, config, distribution, dryrun, instance, integrity, jobs, launch, nodeinstall, parents,
                       pipeline, pve, purge, schedule, schema, secretprints, secretsrc, siteinit, sourcesetup, storage,
                       times, units, waiting)

BUSY_EXIT = 3   # refresh GUEST: nothing failed, but a guest named was busy (its idleCheck) and wasn't refreshed


def version():
    """The release this copy is (common.release)."""
    return common.release()


def secrets_root():
    return os.geteuid() == 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pvebakery", description=__doc__.split("\n\n")[0],
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]),
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"pvebakery {version()}")
    ap.add_argument("--config", help=f"the site config, read at start, so only as the first argument (default: "
                                     f"$PVEBAKERY_CONFIG, else {config.CONFIG_DEFAULT}, else {config.CONFIG_OLD}, "
                                     "the first that's there, else every default)")
    ap.add_argument("--root", default=config.TREE, help="the tree (default: the site config's tree)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    it = sub.add_parser("init", help="a first setup: the site config, this node the runner, and an example tree")
    it.add_argument("--example", metavar="NAME", help="copy this example's tree (examples/NAME) to the config's tree "
                                                      "path, which must be missing or empty")
    it.add_argument("--as-shipped", action="store_true", help="with --example: every file of it (default: hello and "
                                                              "hello-ct without their Ubuntu, AlmaLinux, Rocky "
                                                              "Linux and Alpine recipes and pipelines, and hello "
                                                              "without its fixed-address hello-same)")
    it.add_argument("--ignore-legacy", action="store_true",
                    help=f"write the new config even though {config.CONFIG_OLD} is there (it's then never read)")
    it.add_argument("--no-storage", action="store_true", help="run check only, not storage and cache")
    it.add_argument("--dry-run", action="store_true", help="say what it would write and run; write and run nothing")
    sub.add_parser("check")
    sub.add_parser("sources")
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--due", action="store_true", help="print the enabled pipelines due a build, one per line")
    r.add_argument("--state", default=config.STATE)
    r.add_argument("--sources-file", help="JSON of resolved sources instead of the network (tests)")
    r.add_argument("--now", help="YYYY-MM-DDTHH:MMZ, or without the Z the node's local time (tests)")
    r.add_argument("pipelines", nargs="*")
    sub.add_parser("distribute")
    ri = sub.add_parser("restore-image", help="an archived image back from hooks.restore, to pin again")
    ri.add_argument("image", help="its file name, as its manifest records it "
                                  "(<prefix>-<recipe>-<version>-<build>.qcow2 or .tar.zst)")
    sub.add_parser("daily")
    sub.add_parser("summary")
    rf = sub.add_parser("refresh")
    rf.add_argument("guests", nargs="*", help="launch templates (default: every enabled one)")
    rf.add_argument("--force", action="store_true",
                    help="with GUEST: refresh even if its idleCheck says it's busy (the guest's work is cut off)")
    sub.add_parser("storage")
    c = sub.add_parser("cache")
    c.add_argument("--parents", default=config.PARENTS_RECORD, help="the record of cached parent images")
    u = sub.add_parser("units", help="write the systemd units, named for naming.unit_prefix")
    u.add_argument("dir", help="where (install.sh: /etc/systemd/system)")
    ni = sub.add_parser("install-nodes", help="this release onto the cluster's other nodes")
    ni.add_argument("nodes", nargs="*", metavar="NODE", help="only these nodes, without asking (default: every other "
                                                            "node, after asking)")
    ni.add_argument("--all-nodes", action="store_true", help="every node offered, without asking")
    ni.add_argument("--with-op", action="store_true",
                    help="install.sh --with-op on each node: 1Password's apt repository and op (on the nodes on this "
                         "release too)")
    ni.add_argument("--uninstall", action="store_true",
                    help="install.sh --uninstall: each other node's own install.sh --uninstall, removing pvebakery's "
                         "own files there")
    ni.add_argument("--rollback", metavar="X.Y.Z",
                    help="install.sh --rollback: that older release, from /usr/local/lib/pvebakery, to the nodes on "
                         "a newer one")
    pg = sub.add_parser("purge", help="remove pvebakery's storage and datasets, its state, or both")
    pg.add_argument("--storage", action="store_true",
                    help="the Proxmox storage, then each online node's dataset, with every image in it")
    pg.add_argument("--state", dest="purge_state", action="store_true",
                    help="/etc/pve/priv/pvebakery: the state, the records, the secrets guests were given and the "
                         "secret sources' credentials")
    pg.add_argument("--yes", action="store_true", help="without asking")
    ss = sub.add_parser("secret-source", help="check a secret source (pvebakery.yaml's secrets.sources)")
    ssp = ss.add_subparsers(dest="secret_cmd", required=True)
    sst = ssp.add_parser("test", help="read a ref once, as a refresh would, and report everything but the value")
    sst.add_argument("source", help="a name in secrets.sources")
    sst.add_argument("ref", help="the ref, as a launch template's secrets entry gives it")
    sst.add_argument("--guest", help="the launch template whose name fills {guest}, for a source whose argv has it")
    ssc = ssp.add_parser("set-credential", help="write a source's credential, from a prompt or stdin, never shown")
    ssc.add_argument("source", help="a name in secrets.sources (op: the 1Password token, before it's there too)")
    ssc.add_argument("--file", help="the credential's file in /etc/pve/priv/pvebakery/sources/ (a name there, or "
                                    "its path; default: a 1Password source's token file)")
    ssk = ssp.add_parser("check", help="each node that can be the runner: provider CLI, credential, a test ref")
    ssk.add_argument("sources", nargs="*", help="names in secrets.sources (default: every one)")
    ssk.add_argument("--ref", action="append", default=[], metavar="SOURCE=REF",
                     help="a ref to read from SOURCE on each node (default: none read)")
    ssk.add_argument("--guest", help="the launch template whose name fills {guest}")
    ssk.add_argument("--this-node", action="store_true", help=argparse.SUPPRESS)   # what each node is asked
    ssk.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    se = sub.add_parser("secrets", help="the secrets guests were given")
    sest = se.add_subparsers(dest="secrets_cmd", required=True).add_parser(
        "status", help="each guest's secrets and whether it has the current value, never a value")
    sest.add_argument("guest", nargs="?", help="one launch template (default: every one with secrets)")
    sest.add_argument("--recorded", action="store_true", help="only what guests.json records: no source is read")
    nt = sub.add_parser("notify", help="post TEXT through notify.backend, as the jobs do")
    nt.add_argument("--alert", action="store_true", help="as an alert (slack: the alerts webhook)")
    nt.add_argument("text")
    a = ap.parse_args(argv)
    if a.config is not None and a.config != config.CONFIG_FILE:   # given after another argument, or to main() (tests)
        print(f"{config.LOG_PREFIX}: --config must be the first argument (read at start: {config.CONFIG_FILE or 'none'})",
              file=sys.stderr)
        return 2
    if a.cmd == "init":   # before the tree, which it may write; it takes the tree's path from the config it writes
        if a.root != config.TREE:
            print(f"{config.LOG_PREFIX}: init takes no --root: the tree goes where the config it writes says",
                  file=sys.stderr)
            return 2
        if a.as_shipped and a.example is None:
            print(f"{config.LOG_PREFIX}: init: --as-shipped goes with --example", file=sys.stderr)
            return 2
        return siteinit.init_site(a.example, a.as_shipped, a.ignore_legacy, a.no_storage, a.dry_run)
    if a.cmd == "units":   # before the tree: install.sh runs it before there's one
        return units.write(a.dir)
    if a.cmd == "install-nodes":   # no tree either: install.sh runs it, before there may be one
        if a.uninstall:
            if a.with_op or a.rollback:
                print(f"{config.LOG_PREFIX}: install-nodes --uninstall goes with neither --with-op nor --rollback",
                      file=sys.stderr)
                return 2
            return nodeinstall.uninstall_nodes(all_nodes=a.all_nodes, only=a.nodes)
        return nodeinstall.install_nodes(all_nodes=a.all_nodes, with_op=a.with_op, only=a.nodes, rollback=a.rollback)
    if a.cmd == "notify":   # no tree either: the site config's notify settings only
        return 0 if common.slack(a.text, alert=a.alert) else 1
    if a.cmd == "purge":   # no tree either: it may be gone already
        return purge.purge_cluster(do_storage=a.storage, do_state=a.purge_state, yes=a.yes)
    if a.cmd == "secret-source" and a.secret_cmd == "set-credential":
        return sourcesetup.set_credential(a.source, a.file)
    if a.cmd == "secret-source" and a.secret_cmd == "check":
        return sourcesetup.check(a.sources, a.ref, a.guest, this_node=a.this_node, as_json=a.json)
    if a.cmd == "secret-source":   # the site config's sources only: no tree, no storage, any node
        # A stop or a dropped ssh session unwinds (SystemExit) rather than killing pvebakery outright, so the
        # runner's finally kills the command's process group, which is in its own session, as a refresh's stop does
        # (all but a signal in the moment Popen starts it, before the runner's try).
        def unwind(signum, frame):
            raise SystemExit(128 + signum)
        previous = {s: signal.signal(s, unwind) for s in (signal.SIGTERM, signal.SIGHUP)}
        try:
            return secretsrc.try_source(a.source, a.ref, a.guest)
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
    if a.cmd in ("daily", "summary") and config.CONFIG_FILE is None:   # the timers, before the site config is written
        print(f"{config.LOG_PREFIX}: no site config ({config.CONFIG_DEFAULT}, {config.CONFIG_OLD} or "
              f"$PVEBAKERY_CONFIG): not running {a.cmd}", file=sys.stderr)
        # State in the default directory (a moved state.dir is only in the config): it was set up, so the config is
        # lost, not still to come. The unit fails: the only sign, as where to post is in the config too.
        left = [p for p in (os.path.join(config.CLUSTER_LIB, n) for n in ("state.json", "guests.json"))
                if os.path.exists(p)]
        if left:
            print(f"{config.LOG_PREFIX}: but {left[0]} is there, so pvebakery was set up: nothing is built or "
                  "refreshed until the site config is back (`pvebakery purge --state` if it was removed for good)",
                  file=sys.stderr)
            return 1
        return 0
    config.TREE = os.path.abspath(a.root)   # launch hooks too come from this tree

    # A build of one pipeline or a refresh (what a unit starts) posts an alert when the tree it read doesn't pass,
    # rather than only saying so on stderr; so does the runner's daily run or summary (a timer's: nothing else would
    # say the day built and refreshed nothing). Another node's timer stays quiet, as it does with a good tree.
    unit_job = (a.cmd == "refresh" or a.cmd == "run" and not a.dry_run and not a.due and len(a.pipelines) == 1)
    try:
        tree = schema.check_all(a.root)
    # OSError: a top directory of the tree that can't be listed; TypeError and the rest: wrong shapes the checks didn't
    # name
    except (config.Invalid, OSError, TypeError, KeyError, AttributeError, ValueError) as e:
        if isinstance(e, OSError):   # as the checks name one: its path in the tree, and why
            e = schema.unreadable(os.path.relpath(e.filename, a.root) if e.filename else "the tree", e)
        lines = (e.lines if isinstance(e, schema.Problems) else
                 [str(e) if isinstance(e, config.Invalid) else f"malformed file: {type(e).__name__}: {e}"])
        why = lines[0][:250] + (f" (and {len(lines) - 1} more)" if len(lines) > 1 else "")   # Slack's: [:300]
        timer = a.cmd in jobs.TIMER_RUNS
        off_runner = timer and jobs.not_runner(a.cmd)
        # check_all's: every problem it found, one line each, but the first if the notification below has it whole
        noted = (unit_job or timer and not off_runner) and len(lines[0]) <= 250
        for line in lines[1:] if noted else lines:
            print(f"{config.LOG_PREFIX}: {line}", file=sys.stderr)
        if unit_job:
            what = "guest refresh" if a.cmd == "refresh" else f"image pipeline {a.pipelines[0]}"
            common.slack(f":x: {what} not started on {pve.here()}: the tree doesn't pass its checks ({why[:300]})",
                  alert=True)
        elif timer:
            if off_runner:   # exit 0, as below: its tree is only the runner's concern, and may be an old one
                return 0
            common.slack(f":x: image pipeline's {jobs.TIMER_RUNS[a.cmd]} on {pve.here()} didn't run: the tree doesn't "
                         f"pass its checks ({why[:300]})", alert=True)
        return 1
    if a.cmd == "check":
        n = {k: sum(map(len, d.values())) if k in ("components", "recipes") else len(d) for k, d in tree.items()}
        print("ok: " + ", ".join(f"{n[k]} {k}" for k in tree))
        for line in (config.config_warnings(config.CONFIG_FILE) + schema.memory_warnings(tree)
                     + schema.file_source_warnings(tree) + schema.published_image_warnings(tree)
                     + schedule.window_warnings(tree)):
            print(f"warning: {line}", file=sys.stderr)
        return 0
    if a.cmd == "secrets":   # root only: guests.json and the fingerprint key are in /etc/pve/priv
        if not secrets_root():
            print(f"{config.LOG_PREFIX}: secrets status: run it as root", file=sys.stderr)
            return 2

        def unwind(signum, frame):   # as secret-source test: a source's whole group killed on the way out
            raise SystemExit(128 + signum)
        previous = {s: signal.signal(s, unwind) for s in (signal.SIGTERM, signal.SIGHUP)}
        try:
            return secretprints.secrets_status(tree, a.guest, a.recorded)
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
    if a.cmd == "sources":
        print(json.dumps(dryrun.resolve_all(sorted(set(config.PARENTS) | set(config.RESOLVABLE))), indent=1,
                         sort_keys=True))
        return 0
    if a.cmd == "storage" and jobs.not_runner(a.cmd):
        return 1
    if a.cmd == "storage":   # 3: this node is set up, something else failed (the caller carries on); else it stops
        fails, ready = storage.setup_storage()
        if fails:
            print(f"{config.LOG_PREFIX}: storage: {fails} failure(s)", file=sys.stderr)
        return 0 if not fails else 3 if ready else 2
    # The timers first: a node that isn't the runner exits 0 quietly whatever its storage (not_runner alerts from
    # the daily run if it can't tell), so a storage problem below is the runner's own.
    if a.cmd in ("daily", "summary") and jobs.not_runner(a.cmd):
        return 0
    # Everything else below reads or writes this node's pipeline data: only on its own datasets (fails closed). A dry
    # run given another --state (tests, CI) reads nothing else here.
    if a.cmd != "run" or not a.dry_run or a.state == config.STATE:
        why = storage.storage_ready()
        if why:
            if a.cmd in jobs.TIMER_RUNS:   # the runner's stale-image warning and summary must never stop silently
                common.slack(f":x: image pipeline's {jobs.TIMER_RUNS[a.cmd]} on {pve.here()} didn't run: {why}",
                      alert=True)
            else:
                print(f"{config.LOG_PREFIX}: {why}; not running", file=sys.stderr)
            return 1
    if a.cmd in ("refresh", "distribute", "cache", "restore-image") and jobs.not_runner(a.cmd):
        return 1
    if a.cmd in ("daily", "summary"):   # stopped by systemd (its TimeoutStartSec, a shutdown): said, not silent
        def stopped(signum, frame):
            common.slack(f":x: image pipeline's {jobs.TIMER_RUNS[a.cmd]} on {pve.here()} was stopped (signal {signum}) "
                         f"before it finished", alert=True)
            raise SystemExit(1)
        signal.signal(signal.SIGTERM, stopped)
    if a.cmd == "daily":
        try:
            schedule.daily(tree, times.utc_now())
        except Exception as e:   # anything: the daily run failing silently is how images go stale unseen
            common.slack(f":x: image pipeline's daily run failed: {type(e).__name__}: {e}", alert=True)
            return 1
        return 0
    if a.cmd == "summary":
        try:
            schedule.summary(tree, times.utc_now())   # common.slack prints it (stderr)
        except Exception as e:   # anything, as daily: a bad manifest mustn't end in a journal traceback nobody reads
            common.slack(f":x: image pipeline's weekly summary failed: {type(e).__name__}: {e}", alert=True)
            return 1
        return 0
    if a.cmd == "refresh":
        unknown = [g for g in a.guests if g not in tree["launch-templates"]]
        if unknown:
            print(f"{config.LOG_PREFIX}: no launch template {', '.join(unknown)}", file=sys.stderr)
            return 1
        if a.force and not a.guests:   # never for the scheduled run: every busy guest would be cut off
            print(f"{config.LOG_PREFIX}: refresh --force needs the guests named", file=sys.stderr)
            return 2
        os.makedirs(config.LIB, exist_ok=True)
        busy = []   # guests named that their idleCheck kept from a refresh (launch.refresh_all)
        # From the lock wait on: a stop there is "not started".
        previous = signal.signal(signal.SIGTERM, pipeline.stopped)
        try:
            with jobs.JobLock() as lock:
                # Wait for whatever holds the library (a build that publishes refreshes only its own recipe's guests):
                # a pin or another guest's change mustn't wait for the next run.
                again = not a.guests and jobs.repeatable()   # what the refresh unit runs
                windows = {lt["refreshWindow"] for lt in tree["launch-templates"].values()
                           if lt["enabled"] and lt.get("refreshWindow")} if again else ()
                if jobs.take_lock(lock, "refresh", "refresh", restart=again, windows=sorted(windows)):
                    return 1
                try:
                    # With no names, the scheduled run: it checks up-to-date guests' secrets too (secretRotation)
                    fails = launch.refresh_all(tree, times.utc_now(), a.guests, force=bool(a.guests),
                                               clock=times.utc_now, rotate=not a.guests, skip_idle=a.force,
                                               busy=busy)
                    for name, why in busy:   # not a failure, but not refreshed: say so where it was asked
                        print(f"{config.LOG_PREFIX}: refresh: {name} not refreshed: {why}", file=sys.stderr)
                    # `distribute` gives way to whoever holds the library; a build distributes when it's done, and so
                    # does a refresh, still holding it, so images a `distribute` skipped during a long refresh aren't
                    # left uncopied until the next one.
                    try:
                        dist = distribution.distribute(tree)
                    except instance.BuildFailed:   # stopped by systemd while copying: the next run copies the rest
                        print(f"{config.LOG_PREFIX}: refresh: distribution stopped; the next run copies the rest",
                              file=sys.stderr)
                        dist = 1
                    if dist:
                        print(f"{config.LOG_PREFIX}: refresh: distribute: {dist} node(s) failed", file=sys.stderr)
                    fails += 1 if dist else 0
                finally:
                    jobs.finish_job(lock, "refresh" if again else None)
        except instance.BuildFailed as e:   # stopped by systemd: refresh_each posts one at a guest; anywhere else, here
            if not getattr(e, "posted", False):
                common.slack(f":x: guest refresh on {pve.here()} stopped by systemd outside a guest's refresh; "
                      f"guests not reached keep their image", alert=True)
            return 1
        finally:
            signal.signal(signal.SIGTERM, previous)
        return 1 if fails else BUSY_EXIT if busy else 0
    if a.cmd == "distribute":
        os.makedirs(config.LIB, exist_ok=True)
        with jobs.JobLock() as lock:
            if not lock.take():   # a refresh, or a build that publishes: each distributes when it's done
                print(f"{config.LOG_PREFIX}: a build or refresh is running; it distributes when done")
                return 0
            try:
                other = jobs.mark_job("distribute")
            except OSError as e:
                print(f"{config.LOG_PREFIX}: {config.CLUSTER_LIB}/run.json not written ({e}); "
                      "distribution waits for the next run")
                return 0
            if other:
                print(f"{config.LOG_PREFIX}: an image job runs on {other}; distribution waits for the next run")
                return 0
            try:
                fails = distribution.distribute(tree)
            finally:
                jobs.finish_job(lock)
        if fails:
            print(f"{config.LOG_PREFIX}: distribute: {fails} node(s) failed", file=sys.stderr)
        return 1 if fails else 0
    if a.cmd == "restore-image":   # under the library lock, so no distribute prunes it while it's written
        os.makedirs(config.LIB, exist_ok=True)
        with jobs.JobLock() as lock:
            if not lock.take():
                print(f"{config.LOG_PREFIX}: restore-image: a build, refresh or distribute is running; try again "
                      "when it's done", file=sys.stderr)
                return 1
            try:   # in run.json too, so another node's job (and purge) sees it
                other = jobs.mark_job("restore-image")
            except OSError as e:
                print(f"{config.LOG_PREFIX}: restore-image: {config.CLUSTER_LIB}/run.json not written ({e})",
                      file=sys.stderr)
                return 1
            if other:
                print(f"{config.LOG_PREFIX}: restore-image: an image job runs on {other}; try again when it's done",
                      file=sys.stderr)
                return 1
            try:
                return distribution.restore_image(a.image)
            finally:
                jobs.finish_job(lock)
    if a.cmd == "cache":
        fails = parents.cache(tree, a.parents, times.utc_now())
        if fails:
            print(f"{config.LOG_PREFIX}: cache: {fails} failure(s)", file=sys.stderr)
        return 1 if fails else 0
    unknown = [p for p in a.pipelines if p not in tree["pipelines"]]
    if unknown:
        print(f"{config.LOG_PREFIX}: no pipeline {', '.join(unknown)}", file=sys.stderr)
        return 1
    if not a.dry_run and not a.due:
        if len(a.pipelines) != 1:
            print(f"{config.LOG_PREFIX}: run takes one pipeline (or --dry-run / --due)", file=sys.stderr)
            return 2
        if jobs.not_runner("run"):
            return 1
        try:
            commit = open(os.path.join(a.root, "COMMIT"), encoding="utf-8").read().strip()
        except OSError:
            commit = ""
        now = times.read_time(a.now) if a.now else times.utc_now()
        try:
            return pipeline.run_pipeline(tree, a.pipelines[0], now, commit, a.state, lambda: schema.check_all(a.root))
        except config.Invalid as e:
            print(f"{config.LOG_PREFIX}: {e}", file=sys.stderr)
            return 1
    try:   # with backoff.json's back-offs (load_state), so `run --due` and the dry run honour them
        state = pipeline.load_state(a.state)
    except config.Invalid as e:
        print(f"{config.LOG_PREFIX}: {e}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as e:   # truncated, not JSON, not UTF-8 (all ValueErrors), unreadable
        print(f"{config.LOG_PREFIX}: {a.state}: can't read it: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    now = times.read_time(a.now) if a.now else times.utc_now()
    wanted = sorted({s for name, p in tree["pipelines"].items() if not a.pipelines or name in a.pipelines
                     for s in dryrun.recipe_sources(
                         tree["recipes"][p["recipe"].split("/")[0]][p["recipe"].split("/")[1]])})
    if a.sources_file:
        with open(a.sources_file, encoding="utf-8") as f:
            sources = json.load(f)
    else:
        sources = dryrun.resolve_all(wanted)
    for s in wanted:
        cur = sources.get(s, {})
        why = "unverified" if cur.get("unverified") else "unreachable"   # as the plan's reasons below say it
        print(f"source {s}: {cur.get('version') or why + ' (' + str(cur.get('error')) + ')'}",
              file=sys.stderr if a.due else sys.stdout)
    # A --sources-file (tests) carries the security indexes too, each under its name, as {package: version}.
    names = integrity.security_names(tree, [n for n in tree["pipelines"] if not a.pipelines or n in a.pipelines])
    indexes = {s: sources.get(s) if a.sources_file else integrity.try_security_index(s)[0] for s in names}
    results = dryrun.plan(tree, state, sources, now, a.pipelines, integrity.pending_security(tree, indexes, state))
    if a.due:   # stdout: names only (the caller starts each); the reasons go to stderr for the caller's log
        for name, decision, reasons in results:
            if decision == "build":
                print(name)
                print(f"{config.LOG_PREFIX}: {name} due: {'; '.join(reasons)}", file=sys.stderr)
        return 0
    # Whose turn hasn't come (a dry run given another --state reads nothing else of the cluster's)
    line = {**waiting.queue_since(), **jobs.running()} if a.state == config.STATE else {}
    for name, decision, reasons in results:
        wait = line.get(f"build {name}")
        print(f"pipeline {name}: {decision}{', ' + wait if wait else ''}: {'; '.join(reasons)}")
    if "refresh" in line:
        print(f"guest refresh: {line['refresh']}")
    print("dry run: nothing built")
    return 0
