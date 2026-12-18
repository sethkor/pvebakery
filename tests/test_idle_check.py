"""A launch template's idleCheck on the stub cluster: a busy guest's refresh waits for its next window and is never
forced, the windows it waited are counted and warned about from maxSkips on, a refresh by name still asks and
`--force` doesn't, and the template's checks. Run: tests/run.sh tests/test_idle_check.py

hello's guests are VMs 9001/9002 (two slots) and hello-same 9003 (same identity), on node2 (RefreshBase)."""
import datetime
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk

SAME = 9003
IMG1, IMG2 = "img-hello-1.0.0-1.qcow2", "img-hello-1.0.0-2.qcow2"
PROBE = "/usr/local/bin/idle-probe"


def night(day, hour=3, minute=0):
    """A time in hello-same's 02:00-05:00 window (the node's local time, as NOW)."""
    return datetime.datetime(2026, 10, day, hour, minute)


class IdleCheck(bakery.RefreshBase):

    def setUp(self):
        super().setUp()
        self.lt = self.tree["launch-templates"]["hello-same"]
        self.lt["idleCheck"] = {"command": PROBE}
        self.lt["refreshWindow"] = "02:00-05:00"   # build_tree drops the fixture's: these tests need one

    def image(self, v):
        """The image VM <v>'s root disk came from (a swap imports a new disk; the VM's own `image` is its first)."""
        st = self.node()
        return st["images_of"].get(st["vms"][str(v)]["cfg"]["scsi0"].split(",")[0])

    def probes(self):
        return [s for _, s in self.node().get("scripts", []) if PROBE in s]

    def first_then_built(self, name="hello-same"):
        """<name> made on image 1 (its window out of the way), then image 2 built with it disabled, so nothing has
        refreshed it yet: the refreshes below are the test's, at the times it gives."""
        lt = self.tree["launch-templates"][name]
        window = lt.pop("refreshWindow", None)
        self.enable(name)
        self.assertEqual(self.run_it()[0], 0)
        lt["enabled"] = False
        self.assertEqual(self.run_it()[0], 0)
        lt["enabled"] = True
        if window:
            lt["refreshWindow"] = window

    def refresh_at(self, at, *only, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, at, only, clock=lambda: at, **kw)
        return fails, out.getvalue()

    def idle(self):
        return pk.load_json(pk.idle_path())

    def test_a_first_launch_isnt_asked(self):
        self.enable("hello-same")
        self.lt.pop("refreshWindow", None)
        self.node(fail=[PROBE])
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.vm(SAME)["status"], "running")
        self.assertEqual(self.probes(), [], "nothing runs yet, so nothing to interrupt")

    def test_a_busy_guest_waits_and_is_refreshed_once_idle(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        before = len(self.calls())
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, "busy isn't a failure")
        self.assertEqual(self.image(SAME), IMG1)
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", self.calls()[before:], "never stopped")
        self.assertIn(f"hello-same: not refreshed now: VM {SAME} isn't idle (exit 1: boom); window 1 of 7", out)
        self.assertEqual(self.idle()["hello-same"]["skips"], 1)
        self.assertEqual(self.holds(), {}, "not held: the next window tries again")
        self.assertFalse([t for a, t in self.posts if a], "no alert before maxSkips")
        self.node(fail=[])
        fails, out = self.refresh_at(night(18))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG2)
        self.assertIn(f"hello-same: idleCheck passed in VM {SAME}", out)
        self.assertIn(f"hello-same refreshed: VM {SAME} runs {IMG2}", self.posts[-1][1])
        self.assertNotIn("hello-same", self.idle(), "the count ends with the refresh")

    def test_after_max_skips_it_warns_once_a_day_and_never_forces(self):
        self.lt["idleCheck"]["maxSkips"] = 2
        self.first_then_built()
        self.node(fail=[PROBE])
        self.refresh_at(night(17))
        self.refresh_at(night(17, 3, 45))   # the same night's second run: the same window
        self.assertEqual(self.idle()["hello-same"]["skips"], 1)
        self.assertFalse([t for a, t in self.posts if a])
        self.refresh_at(night(18))
        alerts = [t for a, t in self.posts if a]
        self.assertEqual(len(alerts), 1, alerts)
        self.assertIn(f"guest hello-same: VM {SAME} wasn't idle in 2 refresh windows since", alerts[0])
        self.assertIn(f"still runs {IMG1}, not {IMG2}", alerts[0])
        self.assertIn("`pvebakery refresh --force hello-same` refreshes it now", alerts[0])
        self.refresh_at(night(18, 4))
        self.assertEqual(len([t for a, t in self.posts if a]), 1, "once a day")
        self.refresh_at(night(19))
        self.assertEqual(len([t for a, t in self.posts if a]), 2)
        self.assertEqual(self.idle()["hello-same"]["skips"], 3)
        self.assertEqual(self.image(SAME), IMG1, "never forced")

    def test_outside_its_window_it_isnt_asked(self):
        self.first_then_built()
        self.refresh_at(night(17, 12))
        self.assertEqual(self.probes(), [])

    def test_an_agent_that_cant_answer_counts_as_busy(self):
        self.first_then_built()
        self.patch("AGENT_FROZEN_WAIT", 0)   # refused at once, not retried for a minute
        self.node(refuse={str(SAME): {"guest-exec": -1}})
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG1)
        self.assertIn(f"VM {SAME} isn't idle (not known", out)

    def test_a_check_that_hangs_is_stopped_by_the_guests_timeout(self):
        self.first_then_built()
        self.node(codes={PROBE: 124})   # coreutils timeout's exit: it stopped the check in the guest
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG1)
        self.assertIn(f"VM {SAME} isn't idle (exit 124: stopped after 100 s, or the check's own 124", out)
        self.assertIn(f"exec timeout -k 5 100 bash -c {PROBE}\n", self.probes()[-1])

    def test_a_check_with_no_answer_in_time_is_busy_and_counted(self):
        # the agent's exec still running at IDLE_EXEC (the guest's timeout didn't end it): busy, not "not known"
        bakery.patch(self, "IDLE_EXEC", 0, module="idlecheck")   # out of time at the first exec-status
        self.first_then_built()
        self.node(hang=[PROBE])
        before = len(self.calls())
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG1)
        # ": ran" is what the stub's agent had of its stdout when the exec ran out of time, quoted as any output is
        self.assertIn(f"hello-same: not refreshed now: VM {SAME} isn't idle (no answer in 0 s: ran); window 1 of 7",
                      out)
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", self.calls()[before:], "never stopped")
        self.assertEqual(self.idle()["hello-same"]["skips"], 1, "a window like any busy one")

    def test_a_check_killed_after_ignoring_its_stop_is_busy_and_read_as_either(self):
        self.first_then_built()
        self.node(codes={PROBE: 137})   # 128 + SIGKILL: -k's kill, or any other (out of memory)
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG1)
        self.assertIn(f"VM {SAME} isn't idle (exit 137: SIGKILLed, by timeout if it ignored its stop at 100 s, or by "
                      "something else (out of memory, say)", out)
        self.assertEqual(self.idle()["hello-same"]["skips"], 1, "a window like any busy one")
        self.node(codes={PROBE: 3})
        fails, out = self.refresh_at(night(18))
        self.assertIn(f"VM {SAME} isn't idle (exit 3: boom); window 2 of 7", out, "any other exit is only that")

    def test_a_guest_ha_moved_is_asked_on_the_node_it_runs_on_now(self):
        self.first_then_built()
        self.node(nodes={bakery.LOCAL: "online", bakery.OTHER: "online", "node3": "online"})
        st = self.node()
        st["vms"][str(SAME)]["moved_to"] = "node3"   # since guests.json was written: only node3 answers for it
        self.node(st)
        self.node(fail=[PROBE])
        before = len(self.calls().splitlines())
        fails, out = self.refresh_at(night(17))
        self.assertEqual(fails, 0, out)
        self.assertIn(f"VM {SAME} isn't idle (exit 1: boom)", out, "an answer, not 'not known': asked where it is")
        calls = "\n".join(self.calls().splitlines()[before:])
        self.assertIn(f"/nodes/node3/qemu/{SAME}/agent/exec", calls)
        self.assertNotIn(f"/nodes/{bakery.OTHER}/qemu/{SAME}/agent/exec", calls)
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", calls)

    def test_an_unwritable_idle_json_counts_nothing_and_never_forces(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        common = pk.module("common")
        real = common.write_json

        def write(path, data):
            if os.path.basename(path) == "idle.json":
                raise PermissionError(13, "Permission denied", path)
            return real(path, data)
        with mock.patch.object(common, "write_json", write):
            fails, out = self.refresh_at(night(17))
            self.assertEqual(fails, 0, out)
            self.assertIn("refresh hello-same: idle.json not written (PermissionError); the window not counted", out)
            self.assertIn("window 1 of 7", out)
            fails, out = self.refresh_at(night(18))
            self.assertIn("window 1 of 7", out, "nothing was counted, so tonight's is the first again")
        self.assertEqual(self.image(SAME), IMG1, "still never forced")
        self.assertNotIn("hello-same", self.idle())
        # a count already there that can't be cleared once the guest is refreshed: said, and left for the next run
        row = {"skips": 2, "first": "2026-10-16T17:00Z", "last": "2026-10-17T17:00Z"}
        pk.write_json(pk.idle_path(), {"hello-same": row})
        self.node(fail=[])
        with mock.patch.object(common, "write_json", write):
            fails, out = self.refresh_at(night(19))
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG2)
        self.assertIn("refresh hello-same: its count of busy windows not cleared (PermissionError)", out)
        self.assertEqual(self.idle()["hello-same"], row)
        self.refresh_at(night(20))   # up to date, and writable again: the count ends
        self.assertNotIn("hello-same", self.idle())

    def test_a_window_that_opens_during_the_run_asks_then_and_counts_that_window(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        times = iter([night(17, 1, 50)])   # reached before 02:00, then the clock moves on

        def clock():
            return next(times, night(17, 2, 5))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, night(17, 1, 50), clock=clock), 0, out.getvalue())
        out = out.getvalue()
        self.assertIn("refresh hello-same: its window 02:00-05:00 opened during this run", out)
        self.assertIn(f"hello-same: not refreshed now: VM {SAME} isn't idle (exit 1: boom); window 1 of 7", out)
        self.assertEqual(len(self.probes()), 1, "asked once, when its window opened")
        self.assertEqual(self.idle()["hello-same"]["first"], pk.stamp(night(17, 2, 5)), "counted at the window's time")
        self.assertEqual(self.image(SAME), IMG1)

    def test_the_wrapper_kills_a_hung_command_and_keeps_its_quoting(self):
        bakery.patch(self, "IDLE_GUEST", 1, module="idlecheck")
        bakery.patch(self, "IDLE_KILL_AFTER", 1, module="idlecheck")
        script = pk.module("idlecheck").idle_script
        start = time.monotonic()
        # a command that ignores SIGTERM: the -k SIGKILL ends it
        p = subprocess.run(["bash", "-c", script("trap '' TERM; sleep 30")], capture_output=True, text=True,
                           timeout=20)
        self.assertLess(time.monotonic() - start, 10, "killed by the guest's timeout, not left running")
        # killed by -k's SIGKILL: timeout sends it to itself too (137 through a shell, -9 here)
        self.assertIn(p.returncode, (124, 137, -9), p.stderr)
        p = subprocess.run(["bash", "-c", script("echo \"it's $((1 + 1))\"; exit 3")], capture_output=True,
                           text=True, timeout=20)
        self.assertEqual((p.returncode, p.stdout), (3, "it's 2\n"), p.stderr)
        # a guest without timeout runs the command as it is: a PATH with bash alone
        bare = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bare)
        os.symlink(shutil.which("bash"), os.path.join(bare, "bash"))
        p = subprocess.run([os.path.join(bare, "bash"), "-c", script("echo plain")], capture_output=True, text=True,
                           timeout=20, env={"PATH": bare})
        self.assertEqual((p.returncode, p.stdout), (0, "plain\n"), p.stderr)

    def test_a_busy_guest_named_exits_3_and_says_so(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        err = io.StringIO()
        with mock.patch.object(pk, "check_all", lambda root: self.tree), \
                mock.patch.object(pk, "distribute", lambda tree, log=print: 0), \
                mock.patch.object(sys, "stderr", err), redirect_stdout(io.StringIO()):
            rc = pk.main(["refresh", "hello-same"])
        self.assertEqual(rc, pk.BUSY_EXIT)
        self.assertEqual(pk.BUSY_EXIT, 3)
        self.assertIn(f"refresh: hello-same not refreshed: VM {SAME} isn't idle (exit 1: boom); `pvebakery refresh "
                      "--force hello-same` refreshes it anyway", err.getvalue())
        self.assertEqual(self.image(SAME), IMG1)
        self.node(fail=[])
        with mock.patch.object(pk, "check_all", lambda root: self.tree), \
                mock.patch.object(pk, "distribute", lambda tree, log=print: 0), \
                mock.patch.object(sys, "stderr", io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(pk.main(["refresh", "hello-same"]), 0)
        self.assertEqual(self.image(SAME), IMG2)

    def test_by_name_it_still_asks_and_counts_nothing_and_force_skips_it(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        fails, out = self.refresh_at(night(17, 12), "hello-same", force=True)
        self.assertEqual(self.image(SAME), IMG1)
        self.assertIn(f"VM {SAME} isn't idle (exit 1: boom); `pvebakery refresh --force hello-same` refreshes it "
                      "anyway", out)
        self.assertNotIn("hello-same", self.idle(), "a refresh by name isn't a window")
        n = len(self.probes())
        fails, out = self.refresh_at(night(17, 12), "hello-same", force=True, skip_idle=True)
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.image(SAME), IMG2)
        self.assertEqual(len(self.probes()), n, "--force: not asked")
        self.assertIn("idleCheck skipped (--force)", out)

    def test_an_up_to_date_guest_isnt_asked_and_its_count_ends(self):
        self.first_then_built()
        self.node(fail=[PROBE])
        self.refresh_at(night(17))
        self.assertEqual(self.idle()["hello-same"]["skips"], 1)
        self.refresh_at(night(17, 12), "hello-same", force=True, skip_idle=True)
        self.assertNotIn("hello-same", self.idle(), "the forced refresh ended it")
        # a count left behind (its clear failed, say): the up-to-date pass ends it, without asking
        pk.write_json(pk.idle_path(), {"hello-same": {"skips": 4, "first": "2026-10-13T17:00Z",
                                                      "last": "2026-10-16T17:00Z"}})
        n = len(self.probes())
        fails, out = self.refresh_at(night(18))
        self.assertEqual(len(self.probes()), n, "up to date: nothing to ask")
        self.assertNotIn("hello-same", self.idle())
        self.assertIn("refresh hello-same: its count of busy windows cleared", out)

    def test_a_rotations_count_outlives_the_runs_that_dont_check_its_secrets(self):
        self.first_then_built()
        self.refresh_at(night(17))   # onto image 2: up to date from here
        # a busy rotation counted last night (its secrets are checked once a day, so tonight's runs see no drift)
        row = {"skips": 3, "first": "2026-10-14T17:00Z", "last": "2026-10-17T17:00Z", "rotation": True}
        pk.write_json(pk.idle_path(), {"hello-same": dict(row)})
        self.refresh_at(night(18))
        self.assertEqual(self.idle()["hello-same"], row, "kept: the rotation it counts may still be pending")
        # a rotation's next busy window adds to it
        lines = []
        log = type("Log", (), {"line": lambda _, text: lines.append(text)})()
        skips, _ = pk.note_skip("hello-same", datetime.datetime(2026, 10, 19, 3), log, rotation=True)
        self.assertEqual(skips, 4)
        self.assertTrue(self.idle()["hello-same"]["rotation"])
        # over ROTATION_KEEP since its last busy window: gone (the drift went, or the rotation was made)
        self.refresh_at(night(22))
        self.assertNotIn("hello-same", self.idle())

    def test_a_busy_two_slots_guest_gets_no_new_slot(self):
        self.tree["launch-templates"]["hello"]["idleCheck"] = {"command": PROBE}
        self.first_then_built("hello")
        self.node(fail=[PROBE])
        fails, out = self.refresh_at(night(17), "hello")
        self.assertEqual(fails, 0, out)
        self.assertIsNone(self.vm(9002), "nothing made while the active slot is busy")
        self.assertEqual(self.vm(9001)["status"], "running")
        self.node(fail=[])
        self.refresh_at(night(18), "hello")
        self.assertEqual((self.vm(9002)["image"], self.vm(9001)["status"]), (IMG2, "stopped"))


    def test_two_slots_asks_the_slot_that_runs_not_the_one_guests_json_names(self):
        # guests.json names a stopped slot (a rollback started by hand, say): the running one is what a swap retires
        self.tree["launch-templates"]["hello"]["idleCheck"] = {"command": PROBE}
        self.enable("hello")
        self.run_it()   # 9001
        self.run_it()   # 9002 runs, 9001 stopped
        st = self.guests()
        st["hello"]["active"] = 9001
        pk.write_json(pk.guests_path(), st)
        self.tree["launch-templates"]["hello"]["enabled"] = False
        self.run_it()   # image 3, not refreshed
        self.tree["launch-templates"]["hello"]["enabled"] = True
        self.node(fail=[PROBE])
        fails, out = self.refresh_at(night(17), "hello")
        self.assertIn("hello: not refreshed now: VM 9002 isn't idle", out)
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("stopped", "running"),
                         "the stopped slot not destroyed, the busy one not retired")


class IdleCheckSchema(bakery.TreeCase):

    @property
    def path(self):
        return os.path.join(self.root, "launch-templates", "hello-same.yml")

    def with_check(self, check):
        self.edit(os.path.join("launch-templates", "hello-same.yml"), lambda doc: doc.update(idleCheck=check))

    def test_a_good_one_passes(self):
        self.with_check({"command": "test ! -e /run/busy", "maxSkips": 3})
        pk.check_all(self.root)

    def test_bad_ones_are_refused(self):
        for check, msg in (({"command": ""}, "idleCheck: command"),
                           ({"command": "true", "maxSkips": 0}, "idleCheck: maxSkips"),
                           ({"command": "true", "maxSkips": True}, "idleCheck: maxSkips"),
                           ({"command": "true", "every": 3}, "every"),
                           ("true", "idleCheck: {command"),
                           ({"command": "echo é"}, "idleCheck command: non-ASCII")):
            with self.subTest(check=check):
                with open(self.path, encoding="utf-8") as f:
                    orig = f.read()
                self.with_check(check)
                self.fails(msg)
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(orig)
