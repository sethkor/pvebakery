"""`pvebakery init`: a first setup, on a node after install.sh (README's "Try it" step 2 runs it): the site
config from the release's examples/pvebakery.yaml with this node as runner.node, with --example NAME that example's
tree where the config's `tree` says with its launch templates' `node: node1` set to this node, then `check`, `storage`
and `cache` (--no-storage: `check` only).

What it writes, and never over anything:
- the site config, at config.CONFIG_DEFAULT (/etc/pve/pvebakery/pvebakery.yaml) only, created with O_EXCL. Refused
  if it's there, if another config is given (--config, $PVEBAKERY_CONFIG), if the cluster has pvebakery state already
  (the example's state.dir, and with --ignore-legacy the older per-node config's: pvebakery ran here with a config
  init can't see, such as another node's older per-node one; a custom state.dir in another node's older config isn't
  seen, and `storage`'s cluster-state guard refuses then), where /etc/pve isn't there at all (not a node), or while
  this node's older per-node CONFIG_OLD is there, unless --ignore-legacy (pvebakery then never reads the old file,
  but for init reading its state.dir, and `check` says so until it's removed).
- with --example, the tree: refused unless the path is missing or an empty directory. It's copied into a staging
  directory beside the path first and renamed into place only after the config is written, so a refusal or a failed
  config write (no quorum: /etc/pve is read-only then) leaves neither; a rename that fails after it leaves the config
  only, and says so.
The only change to the copied files is `node: node1` to this node (quoted where YAML would read the name as something
else, such as null or yes), in the config and the launch templates; a stand-in node init leaves (an example's second
node) is printed as a note, to set by hand. Unless --as-shipped, an example drops what a first run doesn't want
(INIT_TRIM). --dry-run makes the same checks and says what it would write and run, writing and running nothing."""
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

from pvebakery import config, nodeinstall, pve

INIT_EXAMPLES = os.path.join(nodeinstall.RELEASE, "examples")   # the release's: examples/<name>/ and pvebakery.yaml
INIT_BIN = os.path.join(nodeinstall.RELEASE, "bin", "pvebakery")
INIT_CONFIG = os.path.join(INIT_EXAMPLES, config.CONFIG_NAME)
# What an example tree drops by default (--as-shipped keeps it), as README's "Try it" says: the disabled Ubuntu,
# AlmaLinux, Rocky Linux and Alpine pipelines and their recipes (and the component versions only those recipes use),
# whose parents `cache` would download onto every node all the same, and a guest with a fixed address from the
# documentation range (192.0.2.0/24), which the first build would launch onto the site's network.
INIT_TRIM = {"hello": ("recipes/hello-ubuntu", "pipelines/hello-ubuntu.yml", "recipes/hello-ubuntu26",
                       "pipelines/hello-ubuntu26.yml", "recipes/hello-almalinux", "pipelines/hello-almalinux.yml",
                       "recipes/hello-rocky", "pipelines/hello-rocky.yml", "recipes/hello-alpine",
                       "pipelines/hello-alpine.yml", "components/hello/1.1.0.yml", "launch-templates/hello-same.yml"),
             "hello-ct": ("recipes/hello-ct-ubuntu", "pipelines/hello-ct-ubuntu.yml", "recipes/hello-ct-ubuntu26",
                          "pipelines/hello-ct-ubuntu26.yml", "recipes/hello-ct-almalinux",
                          "pipelines/hello-ct-almalinux.yml", "recipes/hello-ct-rocky", "pipelines/hello-ct-rocky.yml",
                          "recipes/hello-ct-alpine", "pipelines/hello-ct-alpine.yml", "components/hello-ct/1.1.0.yml",
                          "components/hello-ct/1.2.0.yml")}
INIT_NODE = re.compile(r"(\bnode:[ \t]*)node1(?![\w-])")   # the examples' stand-in node name
INIT_NODES = re.compile(r"^(?:[ \t]*-)?[ \t]*(?:\{|[^#\n]*,)?[ \t]*node:[ \t]*[\"']?([A-Za-z0-9][\w-]*)", re.M)
# ^ every node a launch template names: a `node:` key at a line's start, in a list item or in a flow mapping, not
# in a comment
INIT_STANDIN = re.compile(r"node[0-9]+")   # the examples' stand-in names: node1, node2


def init_node_scalar(node):
    """<node> as a YAML scalar that reads back as that string: quoted where YAML 1.1 would read it as something else
    (null, true, yes, off, all digits)."""
    return node if yaml.safe_load(node) == node else f'"{node}"'


def init_node_notes(files, node):
    """What a copied example's launch templates still need by hand: a stand-in node name init left (an example's
    second node, such as github-actions-runner's node2 row), or this node named twice in one file."""
    notes = []
    for rel, data, _ in files:
        if rel.startswith("launch-templates" + os.sep) and rel.endswith(".yml"):
            names = INIT_NODES.findall(data.decode("utf-8"))
            for other in sorted({n for n in names if n != node and INIT_STANDIN.fullmatch(n)}):
                notes.append(f"{rel} still names {other}, the example's stand-in for another node: set it to one of "
                             f"your nodes, or remove that row, before its first refresh")
            if names.count(node) > 1:
                notes.append(f"{rel} names {node} more than once now: remove the extra row")
    return notes


def init_legacy_state_dir():
    """The state.dir this node's older per-node config names, as written (not $PVEBAKERY_*), or its default when it
    names none; None, with a note, if it can't be read (init then checks the default only). The CLI has loaded the
    file already by then (it's a config_defaults() path), so one today's loader refuses never gets this far."""
    try:
        with open(config.CONFIG_OLD, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        doc = None
    section = doc.get("state", {}) if isinstance(doc, dict) else None
    value = section.get("dir", config.CONFIG["state.dir"][0]) if isinstance(section, dict) else None
    if isinstance(value, str):
        return value
    print(f"note: {config.CONFIG_OLD} can't be read: init checks only the default state.dir for pvebakery's state")
    return None


def init_enabled_pipelines(tree):
    """The names of the tree's pipelines with enabled: true (any that can't be read are left out)."""
    d, names = os.path.join(tree, "pipelines"), []
    for n in sorted(x for x in os.listdir(d) if x.endswith(".yml")) if os.path.isdir(d) else []:
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                doc = yaml.safe_load(f)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if isinstance(doc, dict) and doc.get("enabled") is True:
            names.append(n[:-4])
    return names


def init_examples():
    """The example trees the release ships: each directory of INIT_EXAMPLES with a pipelines/."""
    try:
        names = os.listdir(INIT_EXAMPLES)
    except OSError:
        return []
    return sorted(n for n in names if os.path.isdir(os.path.join(INIT_EXAMPLES, n, "pipelines")))


def init_refuse(why):
    print(f"{config.LOG_PREFIX}: init: {why}; nothing written", file=sys.stderr)
    return 1


def init_tree_files(example, drop, node):
    """[(path in the tree, bytes, mode)] of examples/<example> less <drop>, with this node in its launch templates;
    and the launch templates changed. Raises ValueError on a symlink (the release ships none)."""
    src = os.path.join(INIT_EXAMPLES, example)
    files, changed = [], []
    for d, dirs, names in os.walk(src):
        rel_d = os.path.relpath(d, src)
        dirs[:] = sorted(x for x in dirs if os.path.normpath(os.path.join(rel_d, x)) not in drop)
        for n in dirs + sorted(names):
            if os.path.islink(os.path.join(d, n)):
                raise ValueError(f"{os.path.join(d, n)}: a symlink in the example")
        for n in sorted(names):
            path, rel = os.path.join(d, n), os.path.normpath(os.path.join(rel_d, n))
            if rel in drop:
                continue
            with open(path, "rb") as f:
                data = f.read()
            if rel.startswith("launch-templates" + os.sep) and rel.endswith(".yml"):
                text, k = INIT_NODE.subn(lambda m: m.group(1) + init_node_scalar(node), data.decode("utf-8"))
                if k:
                    data = text.encode("utf-8")
                    changed.append(rel)
            files.append((rel, data, 0o755 if os.stat(path).st_mode & 0o111 else 0o644))
    return files, changed


def init_site(example=None, as_shipped=False, ignore_legacy=False, no_storage=False, dry_run=False):
    """`pvebakery init` (the module docstring). 0 done, 1 refused or a step failed."""
    node = pve.here()
    target = config.CONFIG_DEFAULT
    if not config.NODE_NAME.fullmatch(node):
        return init_refuse(f"this node's name {node!r} isn't a Proxmox VE node name")
    if os.path.lexists(target):
        return init_refuse(f"{target} is there already, and init never overwrites a site config (edit it instead, "
                           f"or remove it to start again)")
    given = config.CONFIG_FILE
    if given is not None and os.path.abspath(given) != os.path.abspath(config.CONFIG_OLD):
        return init_refuse(f"a site config is given ({given}, by --config or $PVEBAKERY_CONFIG): init writes only "
                           f"{target}")
    if os.path.lexists(config.CONFIG_OLD) and not ignore_legacy:
        return init_refuse(f"{config.CONFIG_OLD}, the older per-node site config, is there: move it to {target} "
                           f"(docs/install.md, \"Moving the site config to /etc/pve\") rather than start again, or "
                           f"give --ignore-legacy to write a new one from the example beside it (the old one is then "
                           f"never read)")
    mount = os.path.abspath(config.CONFIG_MOUNT)
    if os.path.abspath(target).startswith(mount + os.sep) and not os.path.isdir(mount):
        return init_refuse(f"{mount} isn't there: init runs on a Proxmox VE node, where the cluster filesystem "
                           f"is mounted there (without it, {target} would land on the root disk)")
    if config.cluster_fs_down():
        return init_refuse(f"{config.CONFIG_MOUNT} isn't mounted or can't be read (is pve-cluster running?)")
    try:
        example_cfg = config.load_config(INIT_CONFIG)
        env_cfg = config.config_env(example_cfg, os.environ)   # $PVEBAKERY_ROOT, _STATE_DIR: the tests'
        tree, state = env_cfg["tree"], env_cfg["state.dir"]
        with open(INIT_CONFIG, encoding="utf-8") as f:
            text, k = INIT_NODE.subn(lambda m: m.group(1) + init_node_scalar(node), f.read())
        mine = yaml.safe_load(text)
    except (config.ConfigError, OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        return init_refuse(f"the release's example config can't be read: {e}")
    if example_cfg["runner.node"] != "node1" or k != 1:
        return init_refuse(f"{INIT_CONFIG}: expected one `node: node1` (runner.node) to set to this node")
    if not (isinstance(mine, dict) and isinstance(mine.get("runner"), dict) and mine["runner"].get("node") == node):
        return init_refuse(f"runner.node wouldn't read back as {node!r} from the config init would write")
    states = {state: f"another node's {config.CONFIG_OLD}?"}
    if ignore_legacy and os.path.lexists(config.CONFIG_OLD):   # this node's older config may name its own state.dir
        legacy = init_legacy_state_dir()
        if legacy is not None:
            states.setdefault(legacy, f"this node's {config.CONFIG_OLD}, whose state.dir it is")
    for s, whose in states.items():
        if os.path.lexists(s):
            return init_refuse(f"{s} is there: pvebakery has run on this cluster already, with a site config init "
                               f"didn't find here ({whose}): move that one to {target} "
                               f"(docs/install.md, \"Moving the site config to /etc/pve\") rather than start again")

    files, changed, drop = [], [], ()
    if example is not None:
        known = init_examples()
        if example not in known:
            return init_refuse(f"no example {example!r} (the release has: {', '.join(known) or 'none'})")
        if os.path.islink(tree) or (os.path.lexists(tree) and not (os.path.isdir(tree) and not os.listdir(tree))):
            return init_refuse(f"{tree} isn't empty: init copies an example only into a new or empty directory")
        drop = () if as_shipped else INIT_TRIM.get(example, ())
        try:
            files, changed = init_tree_files(example, {os.path.normpath(p) for p in drop}, node)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            return init_refuse(f"examples/{example} can't be read: {e}")
    notes = init_node_notes(files, node)
    has_tree = bool(files) or (os.path.isdir(tree) and bool(os.listdir(tree)))
    steps = (["check"] + ([] if no_storage else ["storage", "cache"])) if has_tree else []

    would = "would write" if dry_run else "writing"
    print(f"{would} {target}: {INIT_CONFIG} with runner.node {node}")
    if example is not None:
        print(f"{would} {tree}: examples/{example}" + (f" without {', '.join(drop)}" if drop else "")
              + (f"; node1 set to {node} in {', '.join(changed)}" if changed else ""))
        for note in notes:
            print(f"note: {note}")
    if dry_run:
        for s in steps:
            print(f"would run: pvebakery {s}")
        if not steps:
            print(f"would run nothing more: {tree} has no tree yet")
        print("dry run: nothing written")
        return 0

    staging = None
    if example is not None:
        try:
            os.makedirs(os.path.dirname(tree), mode=0o755, exist_ok=True)
            staging = tempfile.mkdtemp(prefix=".pvebakery-init-", dir=os.path.dirname(tree))
            for rel, data, mode in files:
                path = os.path.join(staging, rel)
                os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
                with open(path, "xb") as f:
                    f.write(data)
                os.chmod(path, mode)
            os.chmod(staging, 0o755)
        except OSError as e:
            if staging:
                shutil.rmtree(staging, ignore_errors=True)
            return init_refuse(f"the tree couldn't be staged beside {tree}: {e}")
    created = False
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "x", encoding="utf-8") as f:
            created = True
            f.write(text)
    except OSError as e:
        if created:
            try:
                os.remove(target)
            except OSError:
                pass
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
        return init_refuse(f"{target} not written ({e}): writing to /etc/pve needs root and a quorate cluster "
                           f"(pvecm status)")
    if staging:
        try:
            os.rename(staging, tree)   # onto a missing or empty directory only: anything else fails
        except OSError as e:
            shutil.rmtree(staging, ignore_errors=True)
            print(f"{config.LOG_PREFIX}: init: {target} is written, but the tree isn't ({e}): remove {target}, "
                  f"empty {tree} and run init again", file=sys.stderr)
            return 1
    print(f"written: {target}" + (f" and {tree}" if staging else ""))

    partly = False
    for i, s in enumerate(steps):
        print(f"running: pvebakery {s}", flush=True)
        rc = subprocess.run([sys.executable, "-I", INIT_BIN, "--config", target, s]).returncode
        if s == "storage" and rc == 3:   # this node is set up, another node failed: cache can still run
            partly = True
        elif rc:   # storage again too if it failed on another node (exit 3) before this step
            rest = " then ".join(f"pvebakery {x}" for x in (["storage"] if partly else []) + steps[i:])
            print(f"{config.LOG_PREFIX}: init: {s} failed (exit {rc}); the config and tree are in place: fix what "
                  f"it says, then run {rest}", file=sys.stderr)
            return 1
    if partly:
        print(f"{config.LOG_PREFIX}: init: storage failed on another node (above); fix it, then run pvebakery "
              f"storage again", file=sys.stderr)
        return 1
    for note in notes:
        print(f"note: {note}")
    if not steps:
        print(f"next: put the tree in {tree}, then pvebakery check, pvebakery storage and pvebakery cache")
    elif no_storage:
        print("next: pvebakery storage and pvebakery cache, then pvebakery run PIPELINE")
    else:
        pipelines = init_enabled_pipelines(tree)
        print(f"next: pvebakery run PIPELINE to build one now ({', '.join(pipelines) or 'none enabled in the tree'});"
              f" the daily run builds the enabled ones when they're due")
    return 0
