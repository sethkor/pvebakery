"""A new VM whose disk import, or a container whose image's extract, passes its time limit, or is met by a systemd stop,
on this node and on another: a build's instance (qm or pct create) and a guest (the API's create). In Proxmox the
import runs in a task with a session of its own, which outlives a killed qm, pct or pvesh; none may be left running,
nor a half-made guest or its disk.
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
from _lxc import Lxc
from bakery import LOCAL, NOW, OTHER, pk

SAME = 9003   # hello-same's VM


class Imports:
    """The creates' own calls, in processes of their own: a time limit and a stop have something to kill."""

    def imports(self, limit=3, stop_after=None):
        """From here on, the 900 s limit of a call that creates a guest is <limit> s, wherever it's given; <stop_after>:
        seconds after the first one starts, systemd's stop (one SIGTERM to this process)."""
        real, timers = pk.subprocess.run, []

        def run(argv, *a, **kw):
            if not re.search(r"import-from|pct create |/lxc --vmid", " ".join(map(str, argv))):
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

    def limits(self, do):
        """The time limits of the commands <do>() runs, but for the reads (pvesh get): [(command, seconds)]."""
        real, seen = pk.subprocess.run, []

        def run(argv, *a, **kw):
            line = " ".join(map(str, argv))
            if "pvesh get " not in line:
                seen.append((line, kw.get("timeout")))
            return real(argv, *a, **kw)
        with mock.patch.object(pk.subprocess, "run", run):
            do()
        return seen

    def assert_a_stop_can_wait_for(self, create, clean_up):
        """instance.CREATE_CLEAN_UP_WORST covers a create's limit, a clean-up's and 5 minutes for the config calls."""
        self.assertGreaterEqual(pk.CREATE_CLEAN_UP_WORST, create + clean_up + 300)
        self.assertGreaterEqual(pk.PUT_BACK_WORST, pk.CREATE_CLEAN_UP_WORST)

    def assert_nothing_left(self, said):
        with open(os.path.join(self.d, "importing"), encoding="utf-8") as f:   # there: an import had begun
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.fail(f"the import's qemu-img still runs\n{said}")
        st = self.node()
        self.assertEqual({v: x["name"] for v, x in st["vms"].items()}, {}, f"no half-made VM\n{said}")
        self.assertEqual(list(st.get("cts", {})), [], f"nor container\n{said}")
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
                                            "within 1 s of being told to: its task, or that task's qemu-img or tar, "
                                            "may still")

    def test_a_create_that_fails_by_itself_is_no_time_limit(self):
        self.patch("run_on", mock.Mock(side_effect=subprocess.CalledProcessError(255, "qm")))
        with self.assertRaises(subprocess.CalledProcessError):
            pk.create_guest("VM 9900", OTHER, [pk.QM, "create", "9900"], 900)

    def test_no_answer_from_the_node_is_not_taken_for_a_stopped_task(self):
        self.patch("run_on", mock.Mock(side_effect=subprocess.TimeoutExpired("ssh", 990)))
        with self.assertRaisesRegex(RuntimeError, "may still run there"):
            pk.create_guest("VM 9900", OTHER, [pk.QM, "create", "9900"], 900)

    def test_a_stop_can_wait_for_a_create_and_a_builds_clean_up(self):
        log = pk.Log(os.path.join(self.d, "logs", "x"))
        made = {"name": "bake-hello-1-build", "tags": "pvebakery-build", "status": "running"}
        self.node(vms={"9900": dict(made, scsi0="x")},
                  cts={"9901": dict(made, rootfs="local-zfs:subvol-9901-disk-0,size=4G")})
        with mock.patch.object(pk.subprocess, "run", mock.Mock()) as run:
            pk.create_guest("VM 9900", LOCAL, [pk.QM, "create", "9900"], pk.CREATE_LIMIT)
        vm = self.limits(lambda: pk.destroy_vm(LOCAL, 9900, log))
        ct = self.limits(lambda: pk.destroy_ct(LOCAL, 9901, log))
        self.assertEqual((len(vm), len(ct)), (2, 3), (vm, ct))
        # a build's two instances, then its staging (60 s, pipeline.build)
        self.assert_a_stop_can_wait_for(run.call_args.kwargs["timeout"],
                                        2 * max(sum(s for _, s in vm), sum(s for _, s in ct)) + 60)

    def test_a_dropped_ssh_says_the_import_may_still_run(self):
        def fails(node, err):
            self.patch("run_on", mock.Mock(side_effect=subprocess.CalledProcessError(255, "ssh", stderr=err)))
            with self.assertRaises(subprocess.CalledProcessError) as cm:
                pk.create_guest("VM 9900", node, [pk.QM, "create", "9900"], 900)
            return cm.exception.stderr
        dropped = "client_loop: send disconnect: Broken pipe\n"
        said = fails(OTHER, dropped)
        self.assertIn("client_loop: send disconnect", said)
        self.assertIn(f"The connection to {OTHER} dropped during VM 9900's create: its task, or that task's qemu-img "
                      "or tar, may still run there", said)
        for node, err in ((OTHER, "unable to create VM 9900: it already exists\n"), (LOCAL, dropped),
                          (OTHER, f"ssh: connect to host {OTHER} port 22: No route to host\n")):
            self.assertEqual(fails(node, err), err)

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

    def test_a_stop_can_wait_for_a_create_and_its_guests_clean_up(self):
        self.image_only(LOCAL)
        made = [s for line, s in self.limits(self.refresh) if "timeout --foreground" in line]
        self.assertEqual((len(made), self.vm(SAME)["status"]), (1, "running"))
        g = pk.Guest(self.tree["launch-templates"]["hello-same"], SAME, pk.Log(os.path.join(self.d, "logs", "x")))
        cleaned = self.limits(g.discard)
        self.assertEqual([line.split()[1:3] for line, _ in cleaned],
                         [["create", f"/nodes/{LOCAL}/qemu/{SAME}/status/shutdown"],
                          ["delete", f"/nodes/{LOCAL}/qemu/{SAME}"]])
        # and Guest.stop's own wait after the shutdown task, and the replica drop's
        self.assert_a_stop_can_wait_for(made[0], sum(s for _, s in cleaned) + pk.SHUTDOWN_TIMEOUT + 60
                                        + pk.REPLICA_DROP_WAIT)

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


class BuildCreateLxc(Lxc, Imports, Helpers, bakery.BuildBase):
    def setUp(self):
        super().setUp()
        self.lxc_setUp()

    def past_its_limit(self):
        self.node(create_hang=20)
        self.imports()
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assert_nothing_left(out)
        self.assertIn("timed out", self.posts[-1][1])

    def test_an_extract_past_its_limit_is_stopped_whole(self):
        self.past_its_limit()

    def test_an_extract_past_its_limit_on_another_node_is_stopped_there(self):
        self.on_other()
        cache = os.path.join(self.d, "nodes", OTHER, "vztmpl")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, bakery.LXC_PARENT["file"]), "wb") as f:   # as pveam cached it there
            f.write(b"TEMPLATE")
        self.past_its_limit()
        self.assertRegex(self.calls(), rf"root@{OTHER} timeout --foreground -k 60 3 pct create 99")


class GuestCreateLxc(Lxc, Imports, bakery.RefreshBase):
    def setUp(self):
        super().setUp()
        self.lxc_setUp()
        self.assertEqual(self.run_it()[0], 0)   # the image only
        self.enable("hello-ct")

    def refresh(self):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW)
        return fails, out.getvalue()

    def past_its_limit(self, node):
        self.tree["launch-templates"]["hello-ct"]["node"] = node
        self.node(create_hang=20)
        self.imports()
        fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        self.assert_nothing_left(out)
        self.assertIn("timed out", self.posts[-1][1])

    def test_an_extract_past_its_limit_is_stopped_whole(self):
        self.past_its_limit(LOCAL)

    def test_an_extract_past_its_limit_on_another_node_is_stopped_there(self):
        self.past_its_limit(OTHER)

    def test_a_stop_during_the_extract_waits_for_it_and_says_whats_left(self):
        self.node(create_hang=5)
        self.imports(limit=60, stop_after=2)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with self.assertRaises(pk.BuildFailed) as cm:
                self.refresh()
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertIn("CT 9011, if it's there, was made but never set up or started", cm.exception.detail)
        ct = self.node()["cts"]["9011"]
        self.assertIn("lt-hello-ct", ct["tags"], "made whole: no create lock, tagged as ours")
        self.assertEqual((ct["status"], ct["cfg"]["onboot"]), ("stopped", "0"))
        self.assertNotIn("lxc/9011/status/start", self.calls())


if __name__ == "__main__":
    unittest.main()
