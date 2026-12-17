"""`pvebakery init` (lib/pvebakery/siteinit.py): the site config from examples/pvebakery.yaml with this node (node2
here, not the example's node1) as runner.node, and with --example an example tree with node2 in its launch templates;
then check, storage and cache. It never writes over a site config, beside the older per-node one without
--ignore-legacy, or into a tree path that isn't empty; --dry-run writes nothing.

The CLI runs as a program with the site config's paths ($PVEBAKERY_CONFIG_DEFAULT, _OLD, _MOUNT) and the tree's
($PVEBAKERY_ROOT) under a temporary directory, so the real `check` runs on what init wrote; storage and cache only with
--no-storage left out, in process, with the commands init starts recorded instead of run."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk

EXAMPLE = os.path.join(bakery.REPO, "examples", "pvebakery.yaml")
NODE = "node2"


class Init(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = t.name
        self.conf = os.path.join(self.d, "pve", "pvebakery", "pvebakery.yaml")
        self.old = os.path.join(self.d, "etc", "pvebakery.yaml")
        self.tree = os.path.join(self.d, "etc", "tree")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PVEBAKERY_")}
        self.env.update({"PVEBAKERY_CONFIG_DEFAULT": self.conf, "PVEBAKERY_CONFIG_OLD": self.old,
                         "PVEBAKERY_CONFIG_MOUNT": os.path.join(self.d, "no-cluster-filesystem"),
                         "PVEBAKERY_ROOT": self.tree, "PVEBAKERY_NODE": NODE, "PVEBAKERY_MOUNTS": "",
                         "PVEBAKERY_STATE_DIR": os.path.join(self.d, "pve", "priv", "lib")})

    def init(self, *args):
        p = subprocess.run([sys.executable, "-I", bakery.BIN, "init", *args], env=self.env, capture_output=True,
                           text=True, timeout=120, check=False)
        return p.returncode, p.stdout + p.stderr

    def read(self, *path):
        with open(os.path.join(*path), encoding="utf-8") as f:
            return f.read()

    def put(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def assertConfig(self):
        """The written config is the example's but for runner.node, this node."""
        mine, example = pk.load_config(self.conf), pk.load_config(EXAMPLE)
        self.assertEqual({k for k in mine.keys() | example.keys() if mine.get(k) != example.get(k)}, {"runner.node"})
        self.assertEqual(mine["runner.node"], NODE)

    def test_example_hello(self):
        rc, out = self.init("--example", "hello", "--no-storage")
        self.assertEqual(rc, 0, out)
        self.assertConfig()
        lt = os.path.join(self.tree, "launch-templates")
        self.assertEqual(sorted(os.listdir(lt)), ["hello.yml"], "hello-same dropped")
        self.assertIn(f"\nnode: {NODE}\n", self.read(lt, "hello.yml"))
        self.assertNotIn("node1", self.read(lt, "hello.yml"))
        self.assertEqual(sorted(os.listdir(os.path.join(self.tree, "recipes"))), ["hello"], "hello-ubuntu dropped")
        self.assertEqual(sorted(os.listdir(os.path.join(self.tree, "pipelines"))), ["hello.yml"])
        # every other file as shipped
        self.assertEqual(self.read(self.tree, "components", "hello", "1.0.0.yml"),
                         self.read(bakery.REPO, "examples", "hello", "components", "hello", "1.0.0.yml"))
        self.assertIn("running: pvebakery check", out)
        self.assertIn("ok: ", out)
        self.assertNotIn("running: pvebakery storage", out)
        self.assertIn("next: pvebakery storage and pvebakery cache", out)
        self.assertEqual([x for x in os.listdir(os.path.dirname(self.tree)) if x != "tree"], [], "no staging left")

    def test_example_hello_ct_drops_the_other_oses(self):
        """hello-ct keeps only its Debian recipe and pipeline, and the component version that recipe uses."""
        rc, out = self.init("--example", "hello-ct", "--no-storage")
        self.assertEqual(rc, 0, out)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tree, "recipes"))), ["hello-ct"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.tree, "pipelines"))), ["hello-ct.yml"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.tree, "components", "hello-ct"))), ["1.0.0.yml"])
        self.assertIn("ok: ", out)

    def test_as_shipped_into_an_empty_directory(self):
        os.makedirs(self.tree)
        rc, out = self.init("--example", "hello", "--as-shipped", "--no-storage")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"\nnode: {NODE}\n", self.read(self.tree, "launch-templates", "hello-same.yml"))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ubuntu")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ubuntu26")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-almalinux")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-rocky")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-alpine")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree, "components", "hello", "1.1.0.yml")))
        self.assertIn("ok: ", out)

    def test_as_shipped_keeps_hello_cts_other_component_version(self):
        rc, out = self.init("--example", "hello-ct", "--as-shipped", "--no-storage")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(os.path.join(self.tree, "components", "hello-ct", "1.1.0.yml")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ct-ubuntu")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ct-ubuntu26")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ct-almalinux")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ct-rocky")))
        self.assertTrue(os.path.isdir(os.path.join(self.tree, "recipes", "hello-ct-alpine")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree, "components", "hello-ct", "1.2.0.yml")))
        self.assertIn("ok: ", out)

    def test_every_example_gets_this_node(self):
        for name in pk.init_examples():
            files, changed = pk.init_tree_files(name, set(), NODE)
            self.assertTrue(changed, name)
            for rel, data, _ in files:
                if rel.startswith("launch-templates"):
                    self.assertNotRegex(data.decode(), r"\bnode:\s*node1\b", f"{name}/{rel}")
        self.assertIn("hello", pk.init_examples())
        self.assertNotIn("secret-sources", pk.init_examples())

    def test_refuses_an_existing_config(self):
        self.put(self.conf, self.read(EXAMPLE))
        before = self.read(self.conf)
        rc, out = self.init("--example", "hello")
        self.assertEqual(rc, 1, out)
        self.assertIn("never overwrites", out)
        self.assertEqual(self.read(self.conf), before)
        self.assertFalse(os.path.exists(self.tree))

    def test_refuses_a_given_config(self):
        self.env["PVEBAKERY_CONFIG"] = EXAMPLE
        rc, out = self.init()
        self.assertEqual(rc, 1, out)
        self.assertIn("a site config is given", out)
        self.assertFalse(os.path.exists(self.conf))

    def test_refuses_a_legacy_config_unless_told(self):
        self.put(self.old, self.read(EXAMPLE))
        rc, out = self.init("--example", "hello", "--no-storage")
        self.assertEqual(rc, 1, out)
        self.assertIn("--ignore-legacy", out)
        self.assertFalse(os.path.exists(self.conf))
        self.assertFalse(os.path.exists(self.tree))
        rc, out = self.init("--example", "hello", "--no-storage", "--ignore-legacy")
        self.assertEqual(rc, 0, out)
        self.assertConfig()
        self.assertIn("is never read while", out)   # check's warning, until it's removed

    def test_refuses_a_cluster_with_state(self):
        os.makedirs(self.env["PVEBAKERY_STATE_DIR"])   # pvebakery ran, with another node's per-node config
        rc, out = self.init("--example", "hello")
        self.assertEqual(rc, 1, out)
        self.assertIn("pvebakery has run on this cluster already", out)
        self.assertFalse(os.path.exists(self.conf))
        self.assertFalse(os.path.exists(self.tree))

    def test_refuses_a_tree_path_that_isnt_empty(self):
        self.put(os.path.join(self.tree, "mine.yml"), "x\n")
        rc, out = self.init("--example", "hello")
        self.assertEqual(rc, 1, out)
        self.assertIn("isn't empty", out)
        self.assertFalse(os.path.exists(self.conf))
        self.assertEqual(os.listdir(self.tree), ["mine.yml"])

    def test_refuses_an_unknown_example(self):
        rc, out = self.init("--example", "nope")
        self.assertEqual(rc, 1, out)
        self.assertIn("the release has: ", out)
        self.assertFalse(os.path.exists(self.conf))

    def test_dry_run_writes_nothing(self):
        rc, out = self.init("--example", "hello", "--dry-run")
        self.assertEqual(rc, 0, out)
        for step in ("check", "storage", "cache"):
            self.assertIn(f"would run: pvebakery {step}", out)
        self.assertIn("without recipes/hello-ubuntu", out)
        self.assertIn("recipes/hello-almalinux", out)
        self.assertIn("recipes/hello-rocky", out)
        self.assertIn("recipes/hello-alpine", out)
        self.assertIn(f"node1 set to {NODE} in launch-templates/hello.yml", out)
        self.assertEqual(sorted(os.listdir(self.d)), [], "nothing written")

    def test_refuses_where_etc_pve_isnt_there(self):
        self.env["PVEBAKERY_CONFIG_DEFAULT"] = os.path.join(self.env["PVEBAKERY_CONFIG_MOUNT"], "pvebakery", "x.yaml")
        rc, out = self.init("--example", "hello")
        self.assertEqual(rc, 1, out)
        self.assertIn("init runs on a Proxmox VE node", out)
        self.assertEqual(sorted(os.listdir(self.d)), [], "nothing written, /etc/pve's stand-in included")

    def test_refuses_the_legacy_configs_own_state_dir(self):
        state = os.path.join(self.d, "old-state")
        os.makedirs(state)
        self.put(self.old, self.read(EXAMPLE).replace("/etc/pve/priv/pvebakery/lib", state))
        rc, out = self.init("--example", "hello", "--no-storage", "--ignore-legacy")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{state} is there: pvebakery has run on this cluster already", out)
        self.assertIn(f"this node's {self.old}, whose state.dir it is", out)
        self.assertFalse(os.path.exists(self.conf))

    def test_a_node_name_yaml_reads_as_something_else(self):
        for node in ("null", "yes", "123"):
            with self.subTest(node=node):
                self.setUp()
                self.env["PVEBAKERY_NODE"] = node
                rc, out = self.init("--example", "hello", "--no-storage")
                self.assertEqual(rc, 0, out)
                self.assertEqual(pk.load_config(self.conf)["runner.node"], node)
                self.assertIn(f'\nnode: "{node}"\n', self.read(self.tree, "launch-templates", "hello.yml"))
                self.assertIn("ok: ", out)

    def test_a_stand_in_node_left_is_a_note(self):
        rc, out = self.init("--example", "github-actions-runner", "--dry-run")
        self.assertEqual(rc, 0, out)   # this node is node2: the example's node1 row is set to it, beside its node2 row
        self.assertIn("note: launch-templates/runner-ephemeral.yml names node2 more than once now", out)
        self.env["PVEBAKERY_NODE"] = "other-host"
        rc, out = self.init("--example", "github-actions-runner", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: launch-templates/runner-ephemeral.yml still names node2, the example's stand-in", out)
        lt = [("launch-templates/x.yml", b"# node: node7\nnode: other-host\n", 0)]
        self.assertEqual(pk.init_node_notes(lt, "other-host"), [], "a comment isn't a row")
        rc, out = self.init("--example", "hello", "--dry-run")
        self.assertNotIn("note:", out)

    def test_without_an_example(self):
        rc, out = self.init("--no-storage")
        self.assertEqual(rc, 0, out)
        self.assertConfig()
        self.assertFalse(os.path.exists(self.tree))
        self.assertNotIn("running:", out)
        self.assertIn("next: put the tree in", out)


class Steps(unittest.TestCase):
    """check, storage and cache, as init starts them (recorded, not run), and where it stops."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.conf = os.path.join(t.name, "pve", "pvebakery.yaml")
        self.tree = os.path.join(t.name, "etc", "tree")
        for name, value in (("CONFIG_DEFAULT", self.conf), ("CONFIG_OLD", os.path.join(t.name, "old.yaml")),
                            ("CONFIG_FILE", None), ("CONFIG_MOUNT", os.path.join(t.name, "none"))):
            bakery.patch(self, name, value)
        env = mock.patch.dict(os.environ, {"PVEBAKERY_ROOT": self.tree, "PVEBAKERY_NODE": NODE,
                                           "PVEBAKERY_STATE_DIR": os.path.join(t.name, "pve", "priv", "lib")})
        env.start()
        self.addCleanup(env.stop)

    def init(self, rcs):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, rcs.get(argv[-1], 0))
        out = io.StringIO()
        with mock.patch.object(pk.module("siteinit").subprocess, "run", run), redirect_stdout(out), \
                mock.patch.object(sys, "stderr", out):
            rc = pk.main(["init", "--example", "hello"])
        return rc, [a[-1] for a in calls], calls, out.getvalue()

    def test_check_storage_cache(self):
        rc, steps, calls, out = self.init({})
        self.assertEqual(rc, 0, out)
        self.assertEqual(steps, ["check", "storage", "cache"])
        for argv in calls:
            self.assertEqual(argv[2:5], [pk.INIT_BIN, "--config", self.conf])
        self.assertIn("next: pvebakery run PIPELINE to build one now (hello)", out)

    def test_next_lists_only_the_enabled_pipelines(self):
        os.makedirs(os.path.dirname(self.tree))
        shutil.copytree(os.path.join(bakery.REPO, "examples", "hello"), self.tree)
        self.assertEqual(pk.init_enabled_pipelines(self.tree), ["hello"], "hello-ubuntu is disabled")

    def test_stops_at_a_failure(self):
        rc, steps, _, out = self.init({"storage": 2})
        self.assertEqual(rc, 1, out)
        self.assertEqual(steps, ["check", "storage"])
        self.assertIn("then run pvebakery storage then pvebakery cache", out)
        self.assertTrue(os.path.isfile(self.conf) and os.path.isdir(self.tree), "both stay in place")

    def test_storage_on_another_node_failing_still_caches(self):
        rc, steps, _, out = self.init({"storage": 3})
        self.assertEqual(rc, 1, out)
        self.assertEqual(steps, ["check", "storage", "cache"])
        self.assertIn("storage failed on another node (above); fix it, then run pvebakery storage again", out)

    def test_storage_on_another_node_then_cache_failing_names_both(self):
        rc, steps, _, out = self.init({"storage": 3, "cache": 1})
        self.assertEqual(rc, 1, out)
        self.assertEqual(steps, ["check", "storage", "cache"])
        self.assertIn("cache failed (exit 1); the config and tree are in place: fix what it says, then run pvebakery "
                      "storage then pvebakery cache", out)


if __name__ == "__main__":
    unittest.main()
