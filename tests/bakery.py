"""bakery: the tests' handle on pvebakery, and what the CLI's suites share (test_*.py import it).

- ``pk``: every name of pvebakery's modules (lib/pvebakery/) in one place. Reading ``pk.X`` reads it; setting it
  (``pk.X = …``, ``mock.patch.object(pk, "X", …)``) sets it on every pvebakery module that has it: the one that
  defines it, where the code reads it as ``<module>.X``, and each that imports it (``subprocess``, ``os``). A name that
  no module has raises instead of patching nothing, and so does one that two modules each define as their own
  (``fingerprint``, ``render``): setting both would leave one module with the other's after the patch is undone, so
  set it on the one meant, ``pk.module("secretprints")``. Reading such a name reads the last module's, by name.
- ``tree()``: tests/fixtures/tree checked by pvebakery (a deep copy each call); ``SOURCES``:
  tests/fixtures/sources.json.
- ``TreeCase``: a copy of the fixture tree to break one file at a time.
- ``BuildBase``: a stub node (tests/stubpve) wired in, in-process, for builds, refreshes and the rest that drive qm,
  pct, pvesh and ssh; ``RefreshBase``: the same with the launch templates' guests on node2.

Set before pvebakery is imported, and inherited by the processes tests start: no mount points (storage_ready checks them
only on a node), the site config tests/fixtures/pvebakery.yaml ($PVEBAKERY_CONFIG: the defaults, and the github-runner
source the fixture tree resolves), this node's name ``node1`` ($PVEBAKERY_NODE, never the host's) and the runner node1
($PVEBAKERY_RUNNER_NODE), and a zone ten hours east of UTC with no daylight saving, as a POSIX rule so no tzdata is
needed: a naive datetime here (NOW) is the node's local time, as pvebakery reads one, and what it writes is UTC with a Z
("2026-10-16T02:00Z" for NOW). Linux is the supported platform (tests/run.sh)."""
import atexit
import copy
import datetime
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import types
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest import mock

import yaml
from stubpve import Stub

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BIN = os.path.join(REPO, "bin", "pvebakery")
FIXTURES = os.path.join(HERE, "fixtures")
TREE = os.path.join(FIXTURES, "tree")
TREE_DIRS = ("components", "recipes", "infrastructure", "distribution", "pipelines", "launch-templates",
             "launch-hooks")
LOCAL = "node1"   # this node
OTHER = "node2"   # the other node: guests' home in RefreshBase, a preferred build node

SITE_CONFIG = os.path.join(FIXTURES, "pvebakery.yaml")   # every default but the sources the fixture tree resolves

os.environ["PVEBAKERY_MOUNTS"] = ""
os.environ["PVEBAKERY_NODE"] = LOCAL
os.environ["PVEBAKERY_RUNNER_NODE"] = LOCAL
os.environ["PVEBAKERY_CONFIG"] = SITE_CONFIG
_LOCKS = tempfile.mkdtemp()   # the cluster's mutex (cluster.py): a plain directory, never pmxcfs's /etc/pve/priv/lock
atexit.register(shutil.rmtree, _LOCKS, ignore_errors=True)
os.environ["PVEBAKERY_PVE_LOCKS"] = os.path.join(_LOCKS, "lock")
os.environ.pop("PVEBAKERY_RUNNER_CHECK", None)
os.environ["TZ"] = "<+10>-10"
time.tzset()


class Bakery(types.ModuleType):
    """pvebakery's modules as one namespace (see the module docstring)."""

    def __init__(self, name, modules):
        super().__init__(name)
        object.__setattr__(self, "_modules", modules)
        for m in modules:
            self.__dict__.update((k, v) for k, v in vars(m).items() if not k.startswith("__"))

    def __setattr__(self, name, value):
        has = [m for m in self._modules if name in vars(m)]
        if not has:
            raise AttributeError(f"no pvebakery module has {name}")
        if len({id(vars(m)[name]) for m in has}) > 1:   # two of their own (pgpkey's and secretprints' fingerprint)
            raise AttributeError(f"pvebakery modules {', '.join(m.__name__ for m in has)} each have their own {name}: "
                                 f"set it on one, pk.module(<name>)")
        for m in has:
            setattr(m, name, value)
        super().__setattr__(name, value)

    def module(self, name):
        """The pvebakery module <name> (config, guest, …) of this load."""
        return next(m for m in self._modules if m.__name__ == "pvebakery." + name)


def load(name="pk", script=BIN):
    """Run the entry <script> as module <name>, with pvebakery's modules imported afresh (so each load reads its own
    config and environment), and return its Bakery. sys.modules and sys.path are left as they were: a second load
    doesn't replace the first's modules. So its classes are its own too: an exception a fresh load raises (a bad
    config's ConfigError) is not pk's class of that name; check its module and name instead."""
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "pvebakery" or k.startswith("pvebakery.")}
    path = list(sys.path)
    try:
        loader = importlib.machinery.SourceFileLoader(name, script)
        entry = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
        loader.exec_module(entry)
        return Bakery(name, [m for k, m in sorted(sys.modules.items()) if k.startswith("pvebakery.")])
    finally:
        for k in [k for k in sys.modules if k == "pvebakery" or k.startswith("pvebakery.")]:
            del sys.modules[k]
        sys.modules.update(saved)
        sys.path[:] = path


pk = load("pk")
_TREE = []


def tree():
    """pk.check_all(TREE), parsed once per process: a deep copy each call, so no test sees another's changes."""
    if not _TREE:
        _TREE.append(pk.check_all(TREE))
    return copy.deepcopy(_TREE[0])


with open(os.path.join(FIXTURES, "sources.json"), encoding="utf-8") as _f:
    SOURCES = json.load(_f)
NOW = datetime.datetime(2026, 10, 16, 12, 0)   # naive: the node's local time (+10:00)
VM_PARENT = dict(SOURCES["debian-13-genericcloud"])
LXC_PARENT = {"version": "13.6-1", "file": "debian-13-standard_13.6-1_amd64.tar.zst",
              "sha512": hashlib.sha512(b"TEMPLATE").hexdigest()}


def patch(test, name, value, module=None):
    """pk.<name> = <value> for the rest of <test>; on pvebakery module <module> alone if given (a name two modules
    each define, such as is_root)."""
    p = mock.patch.object(pk.module(module) if module else pk, name, value)
    p.start()
    test.addCleanup(p.stop)


class TreeCase(unittest.TestCase):
    """A copy of the fixture tree in self.root, to break one file at a time."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        for d in TREE_DIRS:
            shutil.copytree(os.path.join(TREE, d), os.path.join(self.root, d))

    def edit(self, rel, fn):
        p = os.path.join(self.root, rel)
        with open(p, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        fn(doc)
        with open(p, "w", encoding="utf-8") as f:
            yaml.safe_dump(doc, f, sort_keys=False)

    def put(self, rel, doc):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            yaml.safe_dump(doc, f, sort_keys=False)

    def fails(self, msg):
        with self.assertRaises(pk.Invalid) as cm:
            pk.check_all(self.root)
        self.assertIn(msg, str(cm.exception))


def build_tree():
    """The fixture tree for builds: only hello's pipeline, enabled; every launch template disabled and unpinned and
    without a refresh window (the refresh tests turn on the ones they use)."""
    t = tree()
    t["pipelines"] = {"hello": {**t["pipelines"]["hello"], "enabled": True}}
    for lt in t["launch-templates"].values():
        lt["enabled"] = False
        lt.pop("pin", None)
        lt.pop("refreshWindow", None)
    return t


NODE_TOOLS = {"QM": "qm", "PVESM": "pvesm", "QEMU_IMG": "qemu-img", "PVESH": "pvesh", "SSH": "ssh",
              "SYSTEMCTL": "systemctl", "SYSTEMD_RUN": "systemd-run", "PCT": "pct",
              "LXC_USERNSEXEC": "lxc-usernsexec", "ZSTD": "zstd"}


class BuildBase(unittest.TestCase):
    """A stub node (self.stub, its directory self.d) with pvebakery's tools, paths and hooks pointed at it, run
    in-process; notifications collected in self.posts as (alert, text), and on stderr as common.slack's are. No tests
    of its own.

    shared_lib: True puts the cluster's state (CLUSTER_LIB) in this node's lib, False in a directory of its own."""

    shared_lib = False

    def setUp(self):
        self.stub = Stub.for_test(self, kind="node", node=LOCAL)
        self.d = self.stub.dir
        self.node({"import": [], "import_dir": os.path.join(self.d, "import_dir"),   # the parent: a file there (below)
                   "lib_dir": os.path.join(self.d, "lib"), "snippets_dir": os.path.join(self.d, "snippets")})
        self.patch("CLUSTER_RECORDS", os.path.join(self.d, "cluster"))
        # the secret fingerprint key: never the node's /etc/pve/priv one
        self.patch("FINGERPRINT_KEY", os.path.join(self.d, "cluster", "sources", ".fingerprint-key"))
        self.patch("SNIPPET_FILE", os.path.join(self.d, "snippets", pk.CFG["naming.snippet"]))   # each build writes it
        for k, v in NODE_TOOLS.items():
            self.patch(k, self.stub.path(v))
        audit = self.stub.path("pvebakery-vm-audit")   # the journal hooks' command
        self.patch("JOURNAL_EXPORT", (audit, "--export-journal", "{vol}", "{guest}", "{image}"))
        self.patch("JOURNAL_PRUNE", (audit, "--prune-journals"))
        for k in ("LIB", "LOGS", "IMPORT_DIR", "VZTMPL_DIR", "BIN"):
            os.makedirs(os.path.join(self.d, k.lower()))
            self.patch(k, os.path.join(self.d, k.lower()))
        with open(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"]), "wb") as f:   # the cached parent, hashed each build
            f.write(b"PARENT")
        self.clib = os.path.join(self.d, "lib" if self.shared_lib else "cluster-lib")
        self.patch("CLUSTER_LIB", self.clib)
        self.patch("STATE", os.path.join(self.clib, "state.json"))
        self.patch("LOCK_DIR", os.path.join(self.d, "pve-lock"))
        self.patch("RUNNER_NODE", LOCAL)
        self.patch("RUNNER_CHECK", ())
        self.patch("EXEC_POLL", 0)
        self.patch("DOWN_GRACE", 0)   # no waiting for a node that is down
        self.patch("LONG_DOWN", {})
        self.posts = []
        self.patch("slack", lambda text, alert: pk.journal(text) or self.posts.append((alert, text)) or True)
        self.parent = dict(VM_PARENT)
        self.patch("resolve", lambda s: self.parent)
        self.patch("security_index", lambda name: {})
        self.tree = build_tree()
        self.stub.in_process(self, pk)

    def patch(self, name, value):
        patch(self, name, value)

    def node(self, st=None, **kw):
        """The stub node's state, with <st> (replacing it) or <kw> (merged at the top level) written first."""
        if st is None:
            st = self.stub.read()
        st.update(kw)
        return self.stub.write(st)

    def calls(self):
        return self.stub.calls()

    def run_it(self, name="hello"):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = pk.run_pipeline(self.tree, name, NOW, "abc1234def")
        return rc, out.getvalue()

    @contextmanager
    def stop_at(self, match=None):
        """systemd's stop (one SIGTERM to this process) just before the first call whose argv has <match>, or when the
        block calls what this yields; fails the test if it never came. The block's run sets the handler."""
        real, sent = pk.subprocess.run, []

        def stop():
            if not sent:
                sent.append(1)
                signal.raise_signal(signal.SIGTERM)

        def run(argv, *a, **kw):
            if match and match in " ".join(map(str, argv)):
                stop()
            return real(argv, *a, **kw)
        with mock.patch.object(pk.subprocess, "run", run):
            yield stop
        self.assertTrue(sent, "the stop was planted")

    def state(self):
        with open(pk.STATE, encoding="utf-8") as f:
            return json.load(f)

    def scripts(self, kind):
        return [sc for n, sc in self.node()["scripts"] if n.endswith("-" + kind)]

    def local(self):
        return LOCAL

    def remote(self, node):
        return os.path.join(self.d, "nodes", node, "import")


class RefreshBase(BuildBase):
    """BuildBase with the cluster's state in this node's lib, node2 online beside it (the guests' home), and quick
    health checks. enable() turns launch templates on."""

    shared_lib = True

    def setUp(self):
        super().setUp()
        self.node(nodes={LOCAL: "online", OTHER: "online"})
        self.patch("HEALTH_WAIT", 0)
        self.patch("HEALTH_TRIES", 2)
        self.patch("GUESTS", os.path.join(self.d, "lib", "guests.json"))
        self.patch("_VERIFIED", set())   # no image checked by an earlier test counts
        # The guests live on the other node, so a refresh drives them over the nodes' ssh, as on a cluster
        for lt in self.tree["launch-templates"].values():
            if lt.get("node") == LOCAL:
                lt["node"] = OTHER

    def enable(self, *names):
        for n in names:
            self.tree["launch-templates"][n]["enabled"] = True

    def vm(self, v):
        return self.node()["vms"].get(str(v))

    def stopped_at(self, match=None, line=None):
        """refresh_all as a run under systemd, whose stop (one SIGTERM to this process) lands just before the first
        call whose argv has <match>, or at the first journal line that has <line>. Returns the BuildFailed the run
        ended with; fails the test if the stop never came or was lost (the run went on to its end)."""
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with self.stop_at(match) as stop, self.assertRaises(pk.BuildFailed) as cm:
                pk.refresh_all(self.tree, NOW, log_print=lambda text: stop() if line and line in text else None)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        return cm.exception

    def guests(self):
        with open(pk.GUESTS, encoding="utf-8") as f:
            return json.load(f)

    def holds(self):
        return pk.load_json(pk.holds_path())
