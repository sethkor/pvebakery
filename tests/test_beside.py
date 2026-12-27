"""A build with other jobs beside it: a refresh or a distribute between its first step and its publishing, a wait for
the library, and what it publishes, records and prunes when the cluster moved on meanwhile (another build recorded,
its entry in run.json gone, another runner, a tree that no longer passes). On a stub node (bakery.BuildBase);
whatever runs beside the build is played from inside its test stage, in this process."""
import copy
import io
import json
import os
import signal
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

    def staged(self):
        """The files in staging, whichever build's directory they're in."""
        return [f for _, _, files in os.walk(os.path.join(self.d, "staging")) for f in files]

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
            staged.extend(self.staged())
            said.extend(self.distribute())
            self.assertEqual(self.staged(), staged, "untouched")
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

    def test_a_parent_that_cant_be_named_now_isnt_a_failed_build(self):
        """The mutex held too long, no quorum, a run.json that can't be read: they pass, so the next run builds."""
        self.patch("RIDE_OUT", -1)
        for e in (OSError(110, "the cluster's state lock stayed held"), ValueError("run.json unreadable")):
            with self.subTest(e=e), mock.patch.object(pk, "name_parent", mock.Mock(side_effect=e)):
                rc, out = self.run_it()
                self.assertEqual(rc, 1, out)
                self.assertIn("failed at setup (run record)", self.posts[-1][1])
                self.assertIn("Retries at the next run", self.posts[-1][1])
                self.assertNotIn("hello", self.state())
        self.assertEqual(self.run_it()[0], 0)

    def test_a_run_json_that_cant_be_written_for_a_moment_doesnt_end_the_build(self):
        real, fails = pk.name_parent, [OSError(30, "Read-only file system"), ValueError("run.json unreadable")]

        def name_parent(file):
            if fails:
                raise fails.pop()
            return real(file)
        self.patch("LOCK_POLL", 0)
        self.patch("name_parent", name_parent)
        rc, out = self.run_it()
        self.assertEqual((rc, fails), (0, []), out)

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

    def holding(self):
        """A refresh on this node that holds the library, as another process: its JobLock, and its entry in run.json."""
        other = subprocess.Popen(["sleep", "600"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lock = pk.JobLock()
        self.addCleanup(lock.__exit__)
        self.assertTrue(lock.take(), "beside the build")
        self.add_job(LOCAL, pk.queue_proc(other.pid))
        return lock

    def add_job(self, node, proc):
        e = {"node": node, "pid": 7, "proc": proc, "what": "refresh", "recipe": None, "library": True,
             "started": time.time()}
        pk.change_run(lambda entries: entries.append(e))

    def drop_job(self):
        def drop(entries):
            entries[:] = [e for e in entries if e["what"] != "refresh"]
        pk.change_run(drop)

    def each_wait(self, what):
        """<what>(n) in place of the nth pause of the wait for the library."""
        self.patch("LOCK_POLL", FREED_AT)
        real, self.waits = time.sleep, 0

        def sleep(s):
            if s != FREED_AT:
                return real(s)
            self.waits += 1
            self.assertLess(self.waits, 50, "waits for ever")
            return what(self.waits)
        p = mock.patch.object(pk.time, "sleep", sleep)
        p.start()
        self.addCleanup(p.stop)

    def failed_once(self):
        """The same inputs, recorded as failed by an earlier build."""
        def fail():
            raise pk.BuildFailed("test", "smoke", "boom")
        self.meanwhile(fail)
        self.assertEqual(self.build()[0], 1)
        self.assertIn("failed", self.state()["hello"])
        self.posts.clear()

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

    def test_a_lock_file_that_cant_be_opened_is_a_library_thats_taken(self):
        real, broken = pk.JobLock.flock, [1, 1]

        def flock(lock, name, how):
            if name == "library" and broken:
                broken.pop()
                raise OSError(24, "Too many open files")
            return real(lock, name, how)
        self.meanwhile(lambda: None)
        self.each_wait(lambda n: None)
        with mock.patch.object(pk.JobLock, "flock", flock):
            rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.waits, self.images()), (2, [IMAGE.format(1)]), "tried again, then published")

    def test_a_build_that_never_gets_the_library_publishes_and_records_nothing(self):
        self.failed_once()   # so "retries at the next run" is only true once that failure is gone
        self.meanwhile(self.holding)
        self.patch("LOCK_WAIT", 0)
        self.patch("JOB_MAX", 0)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.images(), [])
        self.assertIn("failed at publish (library lock)", self.posts[-1][1])
        self.assertIn("(refresh since ", self.posts[-1][1], "who held it, not this build")
        self.assertIn("Retries at the next run", self.posts[-1][1])
        self.assertNotIn("hello", self.state())
        self.assertEqual([e["what"] for e in pk.run_entries()], ["refresh"], "its own entry cleared")

    def test_a_stop_while_it_waits_for_the_library_isnt_recorded(self):
        self.failed_once()
        self.meanwhile(lambda: self.add_job("node3", "b 7 7"))
        self.node(nodes={LOCAL: "online", "node3": "online"})
        self.patch("ask_node", lambda e: "live")
        self.each_wait(lambda n: signal.raise_signal(signal.SIGTERM))
        rc, out = self.run_it()
        self.assertEqual((rc, self.waits), (1, 1), out)
        self.assertIn("failed at stopped", self.posts[-1][1])
        self.assertIn("Retries at the next run", self.posts[-1][1])
        self.assertNotIn("hello", self.state(), "nor the earlier failure: the image passed its tests")
        self.assertEqual(self.images(), [])
        self.assertEqual(self.node()["vms"], {})

    def test_a_wait_that_couldnt_be_written_down_is_written_at_the_next_try(self):
        """Without it a refresh on this node would go first."""
        refresh, real, fails, phases = pk.JobLock(), pk.change_mine, [], []
        self.addCleanup(refresh.__exit__)

        def change_mine(change):
            if self.ran and not fails:   # past the parent's name: the first write of the wait
                fails.append(1)
                raise OSError(30, "Read-only file system")
            return real(change)
        self.patch("change_mine", change_mine)
        self.meanwhile(lambda: self.assertTrue(refresh.take()))

        def wait(n):
            phases.append(pk.run_entries()[0].get("phase"))
            if n == 2:
                refresh.free()
        self.each_wait(wait)
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual(phases, [None, "publish"])

    def test_another_nodes_processes_are_asked_about_rarely(self):
        self.node(nodes={LOCAL: "online", "node3": "online"})
        asked = []
        self.patch("ask_node", lambda e: asked.append(self.waits) or "live")
        self.meanwhile(lambda: self.add_job("node3", "b 7 7"))
        self.each_wait(lambda n: self.drop_job() if n == 10 else None)
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.waits, asked), (10, [0]), "run.json is read at each try, the node asked once")

    def test_a_state_that_cant_be_read_when_it_would_publish(self):
        def broken():
            with open(pk.STATE, "w", encoding="utf-8") as f:
                f.write("{trunc")
        self.built_once()
        self.meanwhile(broken)
        rc, out = self.build()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.images(), [IMAGE.format(1)])
        self.assertIn("failed at publish (state)", self.posts[-1][1])
        self.assertIn("Not recorded (", self.posts[-1][1])
        with open(pk.STATE, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{trunc", "left for a look")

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

    def stopped_in_the_clean_up(self):
        """run_it, with systemd's stop as its image is cleaned up on the other node, after how the build ended."""
        self.on_other()
        with self.stop_at(f"rm -rf {self.d}/staging/run_"):
            rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("systemd stopped the run", self.posts[-1][1])

    def test_a_stop_as_a_dropped_build_is_cleaned_up_leaves_it_dropped(self):
        rec = self.newer(self.built_once())
        self.meanwhile(lambda: pk.write_json(pk.STATE, {"hello": rec}))
        self.stopped_in_the_clean_up()
        self.assertEqual([a for a, _ in self.posts], [False], "still a routine notification")
        self.assertIn("was dropped, nothing published or recorded", self.posts[0][1])
        self.assertEqual(self.state()["hello"], rec)

    def test_a_stop_as_a_build_without_the_library_is_cleaned_up_isnt_recorded(self):
        self.failed_once()
        self.meanwhile(self.holding)
        self.patch("LOCK_WAIT", 0)
        self.patch("JOB_MAX", 0)
        self.stopped_in_the_clean_up()
        self.assertIn("Retries at the next run", self.posts[-1][1])
        self.assertIn("the tested image wasn't published", self.posts[-1][1])
        self.assertNotIn("hello", self.state())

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

    def test_copying_only_this_image_goes_on_past_a_node_that_fails(self):
        self.built_once()
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.node(nodes={LOCAL: "online", "gone": "online", "node3": "online"}, unreachable=["gone"])
        out = []
        self.assertEqual(pk.copy_out(m, log=out.append), 1, out)
        self.assertTrue(any("gone: FAILED" in x for x in out), out)
        self.assertEqual(os.listdir(self.remote("node3")), [IMAGE.format(1)])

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
