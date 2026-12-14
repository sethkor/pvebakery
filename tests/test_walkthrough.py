"""README.md's "Try it" walkthrough, run as it's written on the stand-in Proxmox VE (tests/stubpve), so it can't go
stale: every line of the ```sh blocks under "## Try it", in order.

- `pvebakery check` runs the real CLI in a process, with the site config and the tree the walkthrough wrote.
- `pvebakery storage` and `pvebakery cache` run in this process on a stub cluster (stubpve's cluster kind), as
  test_storage and test_cache run them.
- Any other `pvebakery` command runs in this process on a stub node (stubpve's node kind, bakery.RefreshBase), as the
  build and refresh suites run them: the one node is node1, sources resolve to the fixtures' (no network), and the
  parent image is in place as `cache` leaves it on a node (the stub cluster's downloads write no file).
- `cd DIR` sets the directory the next shell lines run in.
- Anything else runs in bash, with /etc/pvebakery mapped to a temporary directory, the installed release
  (/usr/local/lib/pvebakery/current) to this repository, and a `hostname` that says node1.

Then the guests are where the walkthrough says: the first build launched VM 9001, the rebuild moved `hello` onto 9002
from the new recipe version, with 9001 stopped for rollback."""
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
from bakery import LOCAL, pk
from stubpve import Stub

README = os.path.join(bakery.REPO, "README.md")
ETC = "/etc/pvebakery"
RELEASE = "/usr/local/lib/pvebakery/current"
ON_CLUSTER = ("storage", "cache")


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
        self.node(nodes={LOCAL: "online"})   # one node
        self.etc = os.path.join(self.d, "etc-pvebakery")
        self.patch("TREE", os.path.join(self.etc, "tree"))   # the site config's tree: the commands' default --root
        self.cluster = Stub.for_test(self, kind="cluster", state={"nodes": {LOCAL: "online"}, "files": {}})
        shim = os.path.join(self.d, "shim")
        os.makedirs(shim)
        with open(os.path.join(shim, "hostname"), "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\necho {LOCAL}\n")
        os.chmod(os.path.join(shim, "hostname"), 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PVEBAKERY_", "STUBPVE"))}
        self.env["PATH"] = shim + os.pathsep + self.env.get("PATH", os.defpath)
        self.cwd = self.d

    def mapped(self, text):
        return text.replace(RELEASE, bakery.REPO).replace(ETC, self.etc)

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
        if args[0] == "check":   # the real CLI and the site config the walkthrough wrote
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", os.path.join(self.etc, "pvebakery.yaml"),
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
            out = self.do(line)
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

    def test_the_section_is_found(self):
        lines = walkthrough()
        self.assertIn("pvebakery run hello", lines)
        self.assertFalse([x for x in lines if x.startswith("```")], "a block's fence read as a command")


if __name__ == "__main__":
    unittest.main()
