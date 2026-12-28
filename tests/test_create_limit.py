"""A new VM whose disk import passes its time limit, or is met by a systemd stop, on this node and on another: a build's
instance (qm create) and a guest (the API's create). In Proxmox the import runs in a task with a session of its own,
which outlives a killed qm or pvesh; none may be left running, nor a half-made VM or its disk.
Run: tests/run.sh tests/test_create_limit.py"""
import fcntl
import io
import os
import re
import signal
import subprocess
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import Helpers
from bakery import LOCAL, NOW, OTHER, pk

SAME = 9003   # hello-same's VM


class Imports:
    """The creates' own calls, in processes of their own: a time limit and a stop have something to kill."""

    def imports(self, limit=3, stop_after=None):
        """From here on, the 900 s limit of a call that imports a disk is <limit> s, wherever it's given; <stop_after>:
        seconds after the first one starts, systemd's stop (one SIGTERM to this process)."""
        real, timers = pk.subprocess.run, []

        def run(argv, *a, **kw):
            if not any("import-from" in str(x) for x in argv):
                return real(argv, *a, **kw)
            if stop_after and not timers:
                timers.append(threading.Timer(stop_after, os.kill, (os.getpid(), signal.SIGTERM)))
                timers[0].start()
                self.addCleanup(timers[0].join)
            kw["timeout"] -= 900 - limit
            return subprocess.run([re.sub(r"\b900\b", str(limit), x) for x in argv], *a, **kw)
        p = mock.patch.object(pk.subprocess, "run", run)
        p.start()
        self.addCleanup(p.stop)

    def assert_nothing_left(self, said):
        with open(os.path.join(self.d, "importing"), encoding="utf-8") as f:   # there: an import had begun
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.fail(f"the import's qemu-img still runs\n{said}")
        st = self.node()
        self.assertEqual({v: x["name"] for v, x in st["vms"].items()}, {}, f"no half-made VM\n{said}")
        self.assertEqual([v for vols in st["strays"].values() for v in vols], [], f"nor its disk\n{said}")


class BuildCreate(Imports, Helpers, bakery.BuildBase):
    def past_its_limit(self):
        self.node(create_hang=20)
        self.imports()
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assert_nothing_left(out)
        self.assertIn("timed out", self.posts[-1][1])

    def test_an_import_past_its_limit_is_stopped_whole(self):
        self.past_its_limit()

    def test_an_import_past_its_limit_on_another_node_is_stopped_there(self):
        self.on_other()
        self.past_its_limit()
        self.assertRegex(self.calls(), rf"root@{OTHER} timeout --foreground -k 60 3 qm create 99")

    def test_a_task_that_doesnt_end_when_told_to_is_said_to_run_on(self):
        self.patch("CREATE_ABORT_WAIT", 1)
        self.node(create_hang=8, create_stuck=True)
        self.imports()
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertRegex(self.posts[-1][1], rf"VM 99\d\d's create on {LOCAL} passed its 900 s, and wasn't seen to end "
                                            "within 1 s of being told to: its task, or that task's qemu-img, may still")

    def test_a_create_that_fails_by_itself_is_no_time_limit(self):
        self.patch("run_on", mock.Mock(side_effect=subprocess.CalledProcessError(255, "qm")))
        with self.assertRaises(subprocess.CalledProcessError):
            pk.create_vm(OTHER, 9900, [pk.QM, "create", "9900"], 900)

    def test_no_answer_from_the_node_is_not_taken_for_a_stopped_task(self):
        self.patch("run_on", mock.Mock(side_effect=subprocess.TimeoutExpired("ssh", 990)))
        with self.assertRaisesRegex(RuntimeError, "may still run there"):
            pk.create_vm(OTHER, 9900, [pk.QM, "create", "9900"], 900)

    def test_a_stop_can_wait_for_a_create_and_its_clean_up(self):
        # the clean-up: destroy_vm's stop and destroy, for a build's two instances
        self.assertGreaterEqual(pk.PUT_BACK_WORST, pk.CREATE_LIMIT + pk.CREATE_ABORT_WAIT + 30 + 2 * (120 + 300))

    def test_a_stop_during_the_import_leaves_nothing(self):
        self.on_other()
        self.node(create_hang=5)
        self.imports(limit=60, stop_after=2)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assert_nothing_left(out)
        self.assertIn("systemd stopped the run", self.posts[-1][1])
        self.assertNotIn("qm start", self.calls())


class GuestCreate(Imports, bakery.RefreshBase):
    def refresh(self):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW)
        return fails, out.getvalue()

    def image_only(self, node):
        """hello's image is built; hello-same, whose home is <node>, has no guest yet."""
        self.assertEqual(self.run_it()[0], 0)
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["node"] = node

    def past_its_limit(self, node):
        self.image_only(node)
        self.node(create_hang=20)
        self.imports()
        fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        self.assert_nothing_left(out)
        self.assertIn("timed out", self.posts[-1][1])
        self.node(create_hang=0)
        fails, out = self.refresh()
        self.assertEqual((fails, self.vm(SAME)["status"], self.vm(SAME)["node"]), (0, "running", node), out)

    def test_an_import_past_its_limit_is_stopped_whole_and_the_next_run_makes_the_guest(self):
        self.past_its_limit(LOCAL)

    def test_an_import_past_its_limit_on_another_node_is_stopped_there(self):
        self.past_its_limit(OTHER)

    def test_a_stop_during_the_import_leaves_nothing(self):
        self.stopped_during_it(LOCAL)

    def test_a_stop_during_the_import_on_another_node_leaves_nothing(self):
        self.stopped_during_it(OTHER)

    def stopped_during_it(self, node):
        self.image_only(node)
        self.node(create_hang=5)
        self.imports(limit=60, stop_after=2)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with self.assertRaises(pk.BuildFailed) as cm:
                self.refresh()
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        self.assert_nothing_left(cm.exception.detail)
        self.assertNotIn(f"qemu/{SAME}/status/start", self.calls())


if __name__ == "__main__":
    unittest.main()
