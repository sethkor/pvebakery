"""README.md's "Try it" walkthrough on the stand-in Proxmox VE (tests/stubpve), so it can't go stale: every line of
the ```sh blocks under "## Try it", in order.

- Shell lines run in bash, with /etc/pve/pvebakery and /etc/pvebakery mapped to temporary directories, the installed
  release (/usr/local/lib/pvebakery/current) to this repository, and a `hostname` that says node2: this node's name
  here, so the walkthrough's sed must change the example's node1 (checked). `cd DIR` sets where the next shell
  lines run.
- `pvebakery check` runs the real CLI in a process with the site config and the tree the walkthrough wrote (the
  test gives their paths as --config and --root: the README's are under /etc/pve/pvebakery and /etc/pvebakery).
- The other `pvebakery` commands run in this process with the test suite's site config (tests/fixtures/pvebakery.yaml)
  and the tree the walkthrough wrote: the test checks the written config differs from the fixture's only in
  runner.node, which it then uses, and in sources. `storage` and `cache` run on a stub cluster (stubpve's cluster
  kind), as test_storage and test_cache run them; `run` and `refresh` on a stub node (the node kind,
  bakery.RefreshBase), as the build and refresh suites do. Sources resolve to the fixtures' (no network), and the
  parent image is in place as `cache` leaves it on a node (the stub cluster's downloads write no file).

Then the guests are where the walkthrough says: the first build launched VM 9001, the rebuild moved `hello` onto 9002
from the new recipe version, with 9001 stopped for rollback, and the last `refresh` changed nothing."""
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
PVE_ETC = "/etc/pve/pvebakery"   # the site config's directory: mapped before ETC, which it doesn't contain
RELEASE = "/usr/local/lib/pvebakery/current"
ON_CLUSTER = ("storage", "cache")
NODE = "node2"   # this node, as `hostname -s` says it: not the example's node1, so the walkthrough's sed is tested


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
        self.patch("TREE", os.path.join(self.etc, "tree"))   # the site config's tree: the commands' default --root
        self.cluster = Stub.for_test(self, kind="cluster", state={"nodes": {NODE: "online"}, "files": {}})
        shim = os.path.join(self.d, "shim")
        os.makedirs(shim)
        with open(os.path.join(shim, "hostname"), "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\necho {NODE}\n")
        os.chmod(os.path.join(shim, "hostname"), 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PVEBAKERY_", "STUBPVE"))}
        self.env["PATH"] = shim + os.pathsep + self.env.get("PATH", os.defpath)
        self.cwd = self.d
        self.configured = False

    def mapped(self, text):
        return text.replace(RELEASE, bakery.REPO).replace(PVE_ETC, self.pve_etc).replace(ETC, self.etc)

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
            self.cluster.in_process(scope, pk)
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
            p = subprocess.run(["bash", "-euo", "pipefail", "-c", self.mapped(line)], cwd=self.cwd, env=self.env,
                               capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(p.returncode, 0, f"{line}\n{p.stdout}{p.stderr}")
            return p.stdout
        args = [self.mapped(a) for a in argv[1:]]
        if args[0] != "check" and not self.configured:
            self.written_config()
            self.configured = True
        if args[0] == "check":   # the real CLI and the site config the walkthrough wrote
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", self.site_config,
                                "--root", os.path.join(self.etc, "tree"), *args], env=self.env, capture_output=True,
                               text=True, timeout=120, check=False)
            rc, out = p.returncode, p.stdout + p.stderr
        elif args[0] in ON_CLUSTER:
            rc, out = self.on_cluster(args)
        else:
            rc, out = self.main(args)
        self.assertEqual(rc, 0, f"{line}\n{out}")
        return out

    def test_the_walkthrough_runs_as_written(self):
        lines = walkthrough()
        commands = [x.split()[1] for x in lines if x.startswith("pvebakery ")]
        for want in ("check", "storage", "cache", "run", "refresh"):
            self.assertIn(want, commands)
        runs = 0
        for line in lines:
            if line.startswith("pvebakery refresh"):
                before = (self.node()["vms"], self.guests())
                calls = len(self.calls())
            out = self.do(line)
            if line.startswith("sed -i") and "hostname" in line:   # this node is the runner and the guest's node
                for f in (self.site_config, os.path.join(self.etc, "tree/launch-templates/hello.yml")):
                    with open(f, encoding="utf-8") as fh:
                        self.assertIn(f"node: {NODE}", fh.read(), f)
            if line.startswith("pvebakery check"):
                self.assertTrue(out.startswith("ok: "), out)
            if line.startswith("pvebakery run "):
                runs += 1
                if runs == 1:   # the first build launched the guest
                    self.assertEqual(self.vm(9001)["status"], "running")
                    self.assertRegex(self.vm(9001)["image"], r"^img-hello-1\.0\.0-\d+\.qcow2$")
        self.assertEqual(runs, 2, "a build, then a rebuild")
        # The rebuild: the component's 1.0.1 (port 8081) built, and hello moved onto its image in the other slot
        self.assertTrue(any("8081" in sc for sc in self.scripts("build")), "the new component version was built")
        self.assertEqual(self.vm(9002)["status"], "running")
        self.assertRegex(self.vm(9002)["image"], r"^img-hello-1\.0\.1-\d+\.qcow2$")
        self.assertEqual(self.vm(9001)["status"], "stopped", "kept for rollback")
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        # The last refresh found hello up to date: no guest made or started, nothing changed
        self.assertEqual((self.node()["vms"], self.guests()), before)
        self.assertNotRegex(self.calls()[calls:], r"create /nodes/\S+/qemu |/status/start")

    def test_the_section_is_found(self):
        lines = walkthrough()
        self.assertIn("pvebakery run hello", lines)
        self.assertFalse([x for x in lines if x.startswith("```")], "a block's fence read as a command")


if __name__ == "__main__":
    unittest.main()
