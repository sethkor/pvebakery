"""Helpers the VM build suites share (test_build_vm.py, test_build_vm_more.py): a mixin for bakery.BuildBase, no
tests of its own."""
import datetime
import fcntl
import io
import json
import os
import shutil
import sys
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, OTHER, VM_PARENT, pk

SECRET = "hello-test-secret"   # a testSecret of pipeline hello, in the tests' secrets directory
SECRET_TEXT = "test-secret-NOT-A-REAL-VALUE\n"
SRCS = {"debian-13-genericcloud": {"version": VM_PARENT["version"]}}   # the parent as the build saw it
RUNNER_SHA = "ab" * 32   # the github-runner release's sha256 in runner_tree() unless given


class Helpers:
    """For a bakery.BuildBase subclass."""

    def secret_setup(self, present=True):
        """A secrets directory with (present) or without pipeline hello's one testSecret."""
        d = os.path.join(self.d, "priv")
        os.makedirs(d)
        if present:
            with open(os.path.join(d, SECRET), "w", encoding="utf-8") as f:
                f.write(SECRET_TEXT)
        self.patch("SECRETS_DIR", d)
        self.tree["pipelines"]["hello"]["testSecrets"] = [SECRET]

    def assert_failed_cleanly(self, rc, stage):
        """A failed build: nothing published or left, an alert naming <stage>; returns the recorded failure."""
        self.assertEqual(rc, 1)
        self.assertEqual([f for f in os.listdir(os.path.join(self.d, "import_dir")) if f != VM_PARENT["file"]], [],
                         "nothing published")
        self.assertEqual(self.node()["vms"], {}, "instances destroyed on failure")
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "no exported file left")
        alert, text = self.posts[-1]
        self.assertTrue(alert, "an alert")
        self.assertIn(f"image pipeline hello failed at {stage}", text)
        self.assertIn("boom", text, "the step's last lines")
        self.assertNotIn("built", self.state()["hello"])
        return self.state()["hello"]["failed"]

    def hold_lock(self, what="refresh"):
        """run.lock held as v0.14.0's job on this node holds it, run.json as that release marks it."""
        os.makedirs(pk.LIB, exist_ok=True)
        lock = open(os.path.join(pk.LIB, "run.lock"), "w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = datetime.datetime(2026, 10, 16, 9, 5).timestamp()
        pk.write_json(os.path.join(pk.CLUSTER_LIB, "run.json"),
                      {"node": LOCAL, "pid": 1, "what": what, "started": started})

    def due_root(self):
        """The fixture tree with only pipeline hello and the launch templates of its recipe; and a sources file.
        Returns (root, sources file)."""
        src = os.path.join(self.d, "src.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump({"debian-13-genericcloud": VM_PARENT}, f)
        root = os.path.join(self.d, "tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(root, d))
        for f in os.listdir(os.path.join(root, "pipelines")):
            if f != "hello.yml":   # never built either: only hello is these tests'
                os.remove(os.path.join(root, "pipelines", f))
        for name, lt in bakery.tree()["launch-templates"].items():
            if lt["recipe"] != "hello":   # their recipes' pipelines are gone
                os.remove(os.path.join(root, "launch-templates", name + ".yml"))
        return root, src

    def due(self, root, src, now):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", io.StringIO()):
            rc = pk.main(["--root", root, "run", "--due", "--state", pk.STATE, "--sources-file", src, "--now", now])
        return rc, out.getvalue()

    def backoffs(self):
        with open(pk.backoff_path(pk.STATE), encoding="utf-8") as f:
            return json.load(f)

    def on_other(self, **kw):
        """Infrastructure default prefers node2, online beside this node with the parent cached there."""
        self.tree["infrastructure"]["default"] = {**self.tree["infrastructure"]["default"], "preferredNode": OTHER}
        self.node(nodes={LOCAL: "online", OTHER: "online"}, **kw)
        cache = os.path.join(self.d, "nodes", OTHER, "import")   # the parent, cached there by `cache`
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, VM_PARENT["file"]), "wb") as f:
            f.write(b"PARENT")

    def builds_here(self, nodes):
        self.on_other()
        self.node(nodes=nodes)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotRegex(self.calls(), rf"root@{OTHER} .*qm create", "distribution still copies it there")
        self.assertRegex(self.calls(), r"(?m)^qm create 99")
        self.assertFalse(os.path.exists(os.path.join(self.d, "nodes", OTHER, "snippets")), "nothing copied there")

    def runner_tree(self, runner="2.330.0", sha=RUNNER_SHA):
        """The fixture tree with pipeline github-actions-runner enabled (every launch template off), and
        github-runner resolving to <runner> with <sha>."""
        self.tree = bakery.tree()
        for lt in self.tree["launch-templates"].values():
            lt["enabled"] = False
        self.patch("resolve", lambda s: {"version": runner, "sha256": sha} if s == "github-runner" else self.parent)

    def daily(self, now=NOW):
        out, self.err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", self.err):
            started = pk.daily(self.tree, now)
        return started, out.getvalue()
