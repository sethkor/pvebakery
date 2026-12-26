"""A build with other jobs beside it: a refresh or a distribute between its first step and its publishing, a wait for
the library, and what it publishes, records and prunes when the cluster moved on meanwhile (another build recorded,
its entry in run.json gone, another runner, a tree that no longer passes). On a stub node (bakery.BuildBase);
whatever runs beside the build is played from inside its test stage, in this process."""
import copy
import io
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import Helpers
from bakery import LOCAL, NOW, OTHER, VM_PARENT, pk

IMAGE = "img-hello-1.0.0-{}.qcow2"
FREED_AT = 0.0123   # LOCK_POLL here: tells the library's wait from any other sleep


class Beside(Helpers, bakery.BuildBase):
    def meanwhile(self, what):
        """<what>() runs while the next build tests its image; says so in self.ran."""
        real, self.ran = pk.cve_scan, []

        def scan(*a):
            if not self.ran:
                self.ran.append(1)
                what()
            return real(*a)
        self.patch("cve_scan", scan)

    def build(self, reload=None):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = pk.run_pipeline(self.tree, "hello", NOW, "abc1234def", reload=reload)
        self.assertTrue(self.ran, out.getvalue())
        self.assertFalse(os.path.exists(pk.run_path()), "its entry in run.json cleared")
        self.assertEqual(self.node()["vms"], {}, "no instance left")
        self.assertEqual(os.listdir(os.path.join(self.d, "staging")), [], "no staging left")
        return rc, out.getvalue()

    def images(self):
        return sorted(f for f in os.listdir(pk.IMPORT_DIR) if f.startswith("img-"))

    def put(self, where, *names):
        os.makedirs(where, exist_ok=True)
        for f in names:
            with open(os.path.join(where, f), "w", encoding="utf-8") as fh:
                fh.write("x")

    def distribute(self):
        out = []
        with mock.patch.object(pk, "running_images", lambda: set()):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        return out

    # ---- the lifecycle beside a build

    def test_a_distribute_beside_a_build_keeps_its_parent_and_its_staging(self):
        """Newer builds of the parent have pushed the build's own past lifecycle.keep: it stays until the build ends."""
        newer = [f"debian-13-genericcloud-amd64-202611{d:02d}-2700.qcow2" for d in (1, 2, 3, 4, 5)]
        self.put(pk.IMPORT_DIR, *newer)
        said, staged = [], []

        def distribute():
            staged.extend(os.listdir(os.path.join(self.d, "staging")))
            said.extend(self.distribute())
            self.assertEqual(os.listdir(os.path.join(self.d, "staging")), staged, "untouched")
        self.meanwhile(distribute)
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual(staged, [IMAGE.format(1)])
        self.assertIn(f"lifecycle: {VM_PARENT['file']} kept on {LOCAL}: a running build uses it", said)
        self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, newer[0])), "an older one no build uses goes")
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])))
        self.distribute()
        self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])), "the build is over")

    def test_the_parent_is_named_before_the_build_looks_for_it(self):
        """So a lifecycle either sees the name, or has deleted the file before the look, which then downloads it."""
        order, name, cached = [], pk.name_parent, pk.cached_files
        self.patch("name_parent", lambda f: order.append(f) or name(f))
        self.patch("cached_files", lambda n, c: order.append("look") or cached(n, c))
        self.meanwhile(lambda: None)
        self.assertEqual(self.build()[0], 0)
        self.assertEqual(order[:2], [VM_PARENT["file"], "look"])

    def test_a_parent_is_deleted_inside_the_mutex_with_a_short_limit(self):
        seen = []

        def remove(node, local, name, log, to_bin=False, timeout=300):
            seen.append((name, timeout, os.path.isdir(os.path.join(pk.LOCK_DIR, pk.MUTEX))))
        self.patch("remove_file", remove)
        self.assertTrue(pk.drop_parent("node3", LOCAL, VM_PARENT["file"], print))
        self.assertEqual(seen, [(VM_PARENT["file"], pk.PARENT_RM, True)])
        self.assertLess(pk.PARENT_RM, pk.MUTEX_LIMIT)

    def test_a_parent_that_goes_as_the_instance_is_made_backs_off_unrecorded(self):
        """An `rm` that outlived its limit on the node: nothing wrong with the recipe, so the next run downloads it."""
        def create(inst, *a, **kw):
            os.remove(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"]))
            raise subprocess.CalledProcessError(255, ["qm", "create"], stderr="volume doesn't exist")
        self.patch("destroy_vm", lambda *a, **kw: None)
        with mock.patch.object(pk.Instance, "create", create), \
                mock.patch.object(pk.Instance, "destroy", lambda inst: None):
            rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("failed at setup (parent)", self.posts[-1][1])
        self.assertIn("back-off", self.posts[-1][1])
        self.assertNotIn("failed", self.state().get("hello", {}))
        self.assertEqual(pk.load_state(pk.STATE)["hello"]["backoff"]["stage"], "setup parent")

    def test_an_image_gone_from_the_bin_meanwhile_doesnt_stop_the_others(self):
        now = time.time()
        self.put(pk.BIN, IMAGE.format(2))
        listed = {IMAGE.format(1): now - 9 * 86400, IMAGE.format(2): now - 8 * 86400}   # the first: just taken out
        with mock.patch.object(pk, "in_bin", lambda: dict(listed)), mock.patch.object(pk, "free_gib", lambda n: 5):
            pk.make_room(LOCAL, 15, print)
            self.assertEqual(os.listdir(pk.BIN), [])
            self.put(pk.BIN, IMAGE.format(2))
            pk.expire(7, print)
        self.assertEqual(os.listdir(pk.BIN), [])

    # ---- the library

    def test_a_build_waits_for_the_library_before_it_publishes(self):
        refresh = pk.JobLock()
        self.addCleanup(refresh.__exit__)
        self.meanwhile(lambda: self.assertTrue(refresh.take(), "beside the build"))
        self.patch("LOCK_POLL", FREED_AT)
        real, before = time.sleep, []

        def sleep(s):
            if s != FREED_AT:
                return real(s)
            before.append(self.images())
            refresh.free()
        with mock.patch.object(pk.time, "sleep", sleep):
            rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual(before, [[]], "nothing published while it waited")
        self.assertIn("waiting to publish", out)
        self.assertEqual(self.images(), [IMAGE.format(1)])

    def test_a_build_that_never_gets_the_library_publishes_and_records_nothing(self):
        refresh = pk.JobLock()
        self.addCleanup(refresh.__exit__)
        self.meanwhile(lambda: self.assertTrue(refresh.take()))
        self.patch("LOCK_WAIT", 0)
        self.patch("JOB_MAX", 0)
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.images(), [])
        self.assertIn("failed at publish (library lock)", self.posts[-1][1])
        self.assertIn("Retries at the next run", self.posts[-1][1])
        self.assertNotIn("hello", self.state())

    # ---- another build of the same pipeline meanwhile

    def built_once(self):
        """A good build recorded and published; its record."""
        self.assertEqual(self.run_it()[0], 0)
        self.posts.clear()
        return self.state()["hello"]

    def newer(self, rec):
        """Another node's build of hello, recorded while this one ran."""
        return {**copy.deepcopy(rec), "build": 2, "image": "img-hello-1.0.0-2", "built": "2026-10-16T02:30Z"}

    def test_a_build_recorded_meanwhile_is_never_published_or_recorded_over(self):
        """This node was cut off, so another took over and built the pipeline, with the same build number; then this
        one came back. Its entry in run.json is still there."""
        rec = self.newer(self.built_once())
        self.meanwhile(lambda: pk.write_json(pk.STATE, {"hello": rec}))
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.images(), [IMAGE.format(1)], "no second build 2")
        self.assertEqual(self.state()["hello"], rec)
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "images", "hello", "1.0.0-2.json")))
        self.assertEqual(len(self.posts), 1, self.posts)
        alert, text = self.posts[0]
        self.assertFalse(alert, "a routine notification")
        self.assertIn("was dropped, nothing published or recorded", text)

    def test_a_failure_isnt_recorded_over_it_either(self):
        rec = self.newer(self.built_once())

        def fail():
            pk.write_json(pk.STATE, {"hello": rec})
            raise pk.BuildFailed("test", "smoke", "boom")
        self.meanwhile(fail)
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.state()["hello"], rec)
        self.assertIn("Not recorded: another build of it was", self.posts[-1][1])

    def test_a_build_whose_entry_is_gone_publishes_nothing(self):
        self.meanwhile(lambda: os.remove(pk.run_path()))
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.images(), [])
        self.assertIn("another node took it for dead", self.posts[-1][1])
        self.assertNotIn("hello", self.state() if os.path.exists(pk.STATE) else {})

    def test_another_pipelines_result_recorded_meanwhile_stays(self):
        rec = self.built_once()
        other = {**copy.deepcopy(rec), "recipe": "hello-ct/1.0.0"}
        self.meanwhile(lambda: pk.write_json(pk.STATE, {"hello": rec, "hello-ct": other}))
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello-ct"], other)
        self.assertEqual(self.state()["hello"]["build"], 2)

    def test_a_failure_that_cant_be_recorded_is_still_posted(self):
        def fail():
            raise pk.BuildFailed("test", "smoke", "boom")
        self.meanwhile(fail)
        self.patch("record_state", mock.Mock(side_effect=OSError(30, "Read-only file system")))
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("failed at test (smoke)", text)
        self.assertIn("Not recorded (OSError", text)

    # ---- the runner or the tree changed meanwhile

    def published_alone(self, rc, out):
        """The image copied to node3 and recorded; nothing pruned, no guest refreshed."""
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello"]["build"], 5)
        self.assertEqual(self.images(), [IMAGE.format(n) for n in range(1, 6)], "nothing pruned here")
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), [IMAGE.format(5), IMAGE.format(9)], "nor there")
        manifests = os.path.join(self.d, "nodes", "node3", "lib", "images", "hello")
        self.assertTrue(os.path.exists(os.path.join(manifests, "1.0.0-5.json")))
        self.assertTrue(any("old images aren't pruned" in t for _, t in self.posts), self.posts)

    def older_images(self):
        self.node(nodes={LOCAL: "online", "node3": "online"})
        self.put(pk.IMPORT_DIR, *(IMAGE.format(n) for n in range(1, 5)))
        self.put(self.remote("node3"), IMAGE.format(9))   # no manifest here: the new runner's, for all this node knows
        self.tree["launch-templates"]["hello"]["enabled"] = True   # a guest the build would have refreshed
        self.patch("refresh_all", lambda *a, **kw: self.fail("a guest refreshed"))

    def test_a_node_that_isnt_the_runner_any_more_prunes_nothing(self):
        self.older_images()
        self.meanwhile(lambda: self.patch("RUNNER_NODE", OTHER))
        self.published_alone(*self.build())
        self.assertTrue(any(f"{OTHER} is the runner" in t for _, t in self.posts), self.posts)

    def test_a_tree_that_no_longer_passes_prunes_nothing_and_alerts(self):
        self.older_images()
        self.meanwhile(lambda: None)

        def reload():
            raise pk.Invalid("pipelines/hello.yml: nonsense")
        self.published_alone(*self.build(reload))
        self.assertTrue(any(a and "pipelines/hello.yml: nonsense" in t for a, t in self.posts), self.posts)

    def test_what_follows_the_build_goes_by_the_tree_as_it_is_then(self):
        newer, seen = copy.deepcopy(self.tree), []
        newer["launch-templates"]["hello"]["enabled"] = True
        self.meanwhile(lambda: None)
        self.patch("distribute", lambda tree, log=print: seen.append(tree) or 0)
        self.patch("refresh_all", lambda tree, *a, **kw: seen.append(tree) or 0)
        rc, out = self.build(lambda: newer)
        self.assertEqual(rc, 0, out)
        self.assertEqual([t is newer for t in seen], [True, True])


if __name__ == "__main__":
    unittest.main()
