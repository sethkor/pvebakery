"""README.md's "Try it" walkthrough on the stand-in Proxmox VE (tests/stubpve), so it can't go stale: every line of
the ```sh blocks under "## Try it", in order.

- Shell lines run in bash, with /etc/pvebakery and /etc/pve/pvebakery mapped to temporary directories (a line
  naming any other /etc path fails, so the teardown's `rm` lines never reach the runner's own). `cd DIR` sets where
  the next shell lines run. A line that starts with one of the stub node's tools (the teardown's `qm`) runs it, with
  the stub node first on PATH, as this node.
- `pvebakery init` runs in this process, from this repository's examples (the installed release's), with the site
  config's path (/etc/pve/pvebakery/pvebakery.yaml) and the tree's (/etc/pvebakery/tree) mapped to temporary ones and
  this node named node2, not the example's node1, so init must set it (checked). The commands it starts (check,
  storage, cache) run as the walkthrough's own lines do, each checked: check must say `ok:`.
- `pvebakery check` runs the real CLI in a process with the site config and the tree the walkthrough wrote (the
  test gives their paths as --config and --root).
- The other `pvebakery` commands run in this process with the test suite's site config (tests/fixtures/pvebakery.yaml)
  and the tree the walkthrough wrote: the test checks the written config differs from the fixture's only in
  runner.node, which it then uses, and in sources. `storage`, `cache` and `purge` run on a stub cluster (stubpve's
  cluster kind), as test_storage, test_cache and test_purge run them (purge as root, with /etc/pve/nodes and the
  secrets' and credentials' directories mapped to temporary ones); `run` and `refresh` on a stub node (the node kind,
  bakery.RefreshBase), as the build and refresh suites do. Sources resolve to the fixtures' (no network), and the
  parent image is in place as `cache` leaves it on a node (the stub cluster's downloads write no file).

Then the guests are where the walkthrough says: the first build launched VM 9001, the rebuild moved `hello` onto 9002
from the new recipe version, with 9001 stopped for rollback, and the last `refresh` changed nothing. The teardown
leaves neither VM, no pvebakery storage or dataset, no state, and neither the site config nor the tree."""
import io
import os
import re
import shlex
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk
from stubpve import Stub

README = os.path.join(bakery.REPO, "README.md")
ETC = "/etc/pvebakery"
PVE_ETC = "/etc/pve/pvebakery"   # the site config's directory
ON_CLUSTER = ("storage", "cache", "purge")
RUN = subprocess.run   # the real one, while init's run replaces it
NODE = "node2"   # this node: not the example's node1, so init's setting it is tested


def walkthrough(path=README):
    """The command lines of the ```sh blocks in <path>'s "## Try it" section: comment and blank lines dropped."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    section = re.search(r"^## Try it\n(.*?)(?=^## )", text, re.MULTILINE | re.DOTALL)
    if not section:
        raise AssertionError(f"{path}: no '## Try it' section")
    lines = []
    for block in re.findall(r"^```sh\n(.*?)^```$", section.group(1), re.MULTILINE | re.DOTALL):
        lines += [x.strip() for x in block.splitlines() if x.strip() and not x.strip().startswith("#")]
    return lines


class Scope:
    """A target for addCleanup whose cleanups run at close(), before the test ends: the stub cluster's wiring for
    one command, laid over the stub node's and taken off again."""

    def __init__(self):
        self._undo = []

    def addCleanup(self, fn, *a, **kw):   # unittest's name, so in_process and patch take it
        self._undo.append((fn, a, kw))

    def close(self):
        while self._undo:
            fn, a, kw = self._undo.pop()
            fn(*a, **kw)


class Walkthrough(bakery.RefreshBase):
    def setUp(self):
        super().setUp()
        self.node(nodes={NODE: "online"})   # one node, named NODE
        env = mock.patch.dict(os.environ, {"STUBPVE_NODE": NODE, "PVEBAKERY_NODE": NODE})
        env.start()
        self.addCleanup(env.stop)
        self.etc = os.path.join(self.d, "etc-pvebakery")
        self.pve_etc = os.path.join(self.d, "etc-pve-pvebakery")
        self.site_config = os.path.join(self.pve_etc, "pvebakery.yaml")
        # pvebakery's own directory in /etc/pve/priv with everything of it where the defaults put it: purge --state
        # removes it whole, and only what it knows by name from a directory elsewhere
        self.priv = os.path.join(self.d, "etc-pve-priv", "pvebakery")
        self.clib = os.path.join(self.priv, "lib")
        for k, v in (("CLUSTER_LIB", self.clib), ("STATE", os.path.join(self.clib, "state.json")),
                     ("GUESTS", os.path.join(self.clib, "guests.json")), ("CLUSTER_RECORDS", self.priv),
                     ("FINGERPRINT_KEY", os.path.join(self.priv, "sources", ".fingerprint-key"))):
            self.patch(k, v)
        self.pve_nodes = os.path.join(self.d, "etc-pve-nodes")   # the guests' configs, which purge --storage reads:
        for kind in ("qemu-server", "lxc"):   # the stub node keeps its guests in its state, so this node's are empty
            os.makedirs(os.path.join(self.pve_nodes, NODE, kind))
        self.patch("TREE", os.path.join(self.etc, "tree"))   # the site config's tree: the commands' default --root
        self.cluster = Stub.for_test(self, kind="cluster", state={"nodes": {NODE: "online"}, "files": {}})
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PVEBAKERY_", "STUBPVE"))}
        self.cwd = self.d
        self.configured = False
        self.init_steps = []

    def mapped(self, text):
        return text.replace(PVE_ETC, self.pve_etc).replace(ETC, self.etc)

    def main(self, args):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = pk.main(args)
        return rc, out.getvalue()

    def on_cluster(self, args):
        """<args> through pk.main on the stub cluster, as test_storage and test_cache wire it."""
        scope = Scope()
        try:
            self.cluster.activate(scope)   # zfs, pvesh and pvesm by name, first on PATH
            base = os.path.join(self.cluster.dir, "base")   # where the zfs stub mounts the dataset
            for k, v in bakery.NODE_TOOLS.items():   # by name again, not the stub node's
                bakery.patch(scope, k, v)
            for k, v in (("BASE", base), ("STORE", os.path.join(base, "store")), ("LIB", os.path.join(base, "lib")),
                         ("SSH", self.cluster.path("local-ssh")),
                         ("PARENTS_RECORD", os.path.join(self.clib, "parents.json"))):
                bakery.patch(scope, k, v)
            if args[0] == "purge":   # as root, never the runner's /etc/pve: guests' configs and the priv paths
                for k, v in (("PVE_NODES", self.pve_nodes), ("SECRETS_DIR", os.path.join(self.priv, "secrets")),
                             ("SOURCES_DIR", os.path.join(self.priv, "sources"))):
                    bakery.patch(scope, k, v)
                bakery.patch(scope, "is_root", lambda: True, "nodeinstall")
            self.cluster.in_process(scope, pk)
            return self.main(args)
        finally:
            scope.close()

    def init(self, args):
        """`pvebakery init` through pk.main, writing the site config and the tree at the test's paths. The commands
        it starts run through step(), as the walkthrough's own lines do, and each must succeed (check saying ok:).
        subprocess.run is replaced as test_init replaces it, so any other process (the stubs') still runs."""
        def run(argv, *a, **kw):
            if not (isinstance(argv, list) and argv[1:3] == ["-I", pk.INIT_BIN]):
                return RUN(argv, *a, **kw)
            self.assertEqual(argv[-3:-1], ["--config", self.site_config])
            rc, out = self.step(argv[-1:])
            self.init_steps.append(argv[-1])
            self.assertEqual(rc, 0, f"init's pvebakery {argv[-1]}\n{out}")
            if argv[-1] == "check":
                self.assertTrue(out.startswith("ok: "), out)
            return subprocess.CompletedProcess(argv, rc)
        scope = Scope()
        try:
            for k, v in (("CONFIG_DEFAULT", self.site_config), ("CONFIG_OLD", os.path.join(self.etc, "pvebakery.yaml")),
                         ("CONFIG_FILE", None), ("CONFIG_MOUNT", os.path.join(self.d, "no-cluster-filesystem"))):
                bakery.patch(scope, k, v)
            for p in (mock.patch.object(pk.module("siteinit").subprocess, "run", run),
                      mock.patch.dict(os.environ, {"PVEBAKERY_ROOT": os.path.join(self.etc, "tree"),
                                                   "PVEBAKERY_STATE_DIR": os.path.join(self.d, "no-state")})):
                p.start()
                scope.addCleanup(p.stop)
            return self.main(args)
        finally:
            scope.close()

    def written_config(self):
        """The site config the walkthrough wrote, against the fixture's that pk runs with: only runner.node and the
        sources may differ. Sets pk's runner from it."""
        conf = self.site_config
        with open(conf, encoding="utf-8") as f:
            self.assertIn(f"node: {NODE}", f.read())
        mine, fixture = pk.load_config(conf), pk.load_config(bakery.SITE_CONFIG)
        differ = {k for k in mine.keys() | fixture.keys() if mine.get(k) != fixture.get(k)}
        self.assertEqual({k for k in differ if not k.startswith("sources")}, {"runner.node"})
        self.assertEqual(mine["runner.node"], NODE)
        self.patch("RUNNER_NODE", mine["runner.node"])

    def do(self, line):
        """Run one line of the walkthrough; returns its output."""
        argv = shlex.split(line, comments=True)
        if argv[0] == "cd":
            self.cwd = os.path.join(self.cwd, self.mapped(argv[1]))
            return ""
        if argv[0] != "pvebakery":
            cmd = self.mapped(line)
            self.assertNotIn("/etc/", cmd, f"{line}: a path the test doesn't map")
            env = self.env
            if argv[0] in self.stub.tools:   # qm: the stub node's, as this node
                env = dict(self.stub.env(self.env), STUBPVE_NODE=NODE)
            p = RUN(["bash", "-euo", "pipefail", "-c", cmd], cwd=self.cwd, env=env,
                    capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(p.returncode, 0, f"{line}\n{p.stdout}{p.stderr}")
            return p.stdout
        rc, out = self.step([self.mapped(a) for a in argv[1:]])
        self.assertEqual(rc, 0, f"{line}\n{out}")
        return out

    def step(self, args):
        """One pvebakery command, from the walkthrough or started by init: (exit status, output)."""
        if args[0] not in ("init", "check") and not self.configured:
            self.written_config()
            self.configured = True
        if args[0] == "init":
            return self.init(args)
        if args[0] == "check":   # the real CLI and the site config the walkthrough wrote
            p = RUN([sys.executable, "-I", bakery.BIN, "--config", self.site_config,
                     "--root", os.path.join(self.etc, "tree"), *args], env=self.env, capture_output=True, text=True,
                    timeout=120, check=False)
            return p.returncode, p.stdout + p.stderr
        if args[0] in ON_CLUSTER:
            return self.on_cluster(args)
        return self.main(args)

    def test_the_walkthrough_runs_as_written(self):
        lines = walkthrough()
        commands = [x.split()[1] for x in lines if x.startswith("pvebakery ")]
        for want in ("init", "check", "run", "refresh", "purge"):
            self.assertIn(want, commands)
        runs = 0
        for line in lines:
            if line.startswith("pvebakery refresh"):
                before = (self.node()["vms"], self.guests())
                calls = len(self.calls())
            out = self.do(line)
            if line.startswith("pvebakery init"):   # this node is the runner and the guest's node; then the steps
                for f in (self.site_config, os.path.join(self.etc, "tree/launch-templates/hello.yml")):
                    with open(f, encoding="utf-8") as fh:
                        self.assertIn(f"node: {NODE}", fh.read(), f)
                self.assertEqual(sorted(os.listdir(os.path.join(self.etc, "tree/launch-templates"))), ["hello.yml"],
                                 "hello-same dropped")
                self.assertEqual(self.init_steps, ["check", "storage", "cache"], out)
            if line.startswith("pvebakery check"):
                self.assertTrue(out.startswith("ok: "), out)
            if line.startswith("pvebakery run "):
                runs += 1
                if runs == 1:   # the first build launched the guest
                    self.assertEqual(self.vm(9001)["status"], "running")
                    self.assertRegex(self.vm(9001)["image"], r"^img-hello-1\.0\.0-\d+\.qcow2$")
                else:   # the rebuild: the component's 1.0.1 (port 8081) built, hello moved onto it in the other slot
                    self.assertTrue(any("8081" in sc for sc in self.scripts("build")), "the new version was built")
                    self.assertEqual(self.vm(9002)["status"], "running")
                    self.assertRegex(self.vm(9002)["image"], r"^img-hello-1\.0\.1-\d+\.qcow2$")
                    self.assertEqual(self.vm(9001)["status"], "stopped", "kept for rollback")
                    self.assertEqual(self.guests()["hello"]["active"], 9002)
            if line.startswith("pvebakery refresh"):   # hello up to date: no guest made or started, nothing changed
                self.assertEqual((self.node()["vms"], self.guests()), before)
                self.assertNotRegex(self.calls()[calls:], r"create /nodes/\S+/qemu |/status/start")
        self.assertEqual(runs, 2, "a build, then a rebuild")
        # The teardown: both slots destroyed, the storage, its dataset and the state gone, then the config and tree
        self.assertIsNone(self.vm(9001))
        self.assertIsNone(self.vm(9002))
        self.assertNotIn(pk.STORAGE, [e["storage"] for e in self.cluster.read().get("storages", [])])
        with open(os.path.join(self.cluster.dir, "datasets"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "", "zfs destroy -r of the dataset")
        self.assertRegex(self.cluster.calls(), rf"(?m)^zfs destroy -r {re.escape(pk.DATASET)}$")
        for gone in (os.path.join(self.cluster.dir, "base"), self.clib, pk.CLUSTER_RECORDS, self.site_config,
                     os.path.join(self.etc, "tree")):
            self.assertFalse(os.path.lexists(gone), gone)

    def test_the_section_is_found(self):
        lines = walkthrough()
        self.assertIn("pvebakery run hello", lines)
        self.assertFalse([x for x in lines if x.startswith("```")], "a block's fence read as a command")


if __name__ == "__main__":
    unittest.main()
