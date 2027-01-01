"""Refreshing VM guests on the stub cluster, part two: a same-identity swap cut off by SIGKILL and resumed by the next
run, old disks that won't delete yet, the journal export before a disk or slot goes and the lifecycle's prune, pins,
a dispatcher's launch (secrets, files, a key read back, the handover), a warm pool, refresh windows and stops, and
template VMs. Run: tests/run.sh tests/test_refresh_vm_more.py"""
import base64
import copy
import datetime
import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import types
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, OTHER, pk

SAME = 9003   # hello-same's VM
IMPORT = f"\npvesh set /nodes/{OTHER}/qemu/{SAME}/config --scsi0 local-zfs:0,import-from"   # a swap's, on its node
IMG1, IMG2, IMG3 = (f"img-hello-1.0.0-{n}.qcow2" for n in (1, 2, 3))


def ed25519(n):
    """A made-up ed25519 public key (`ssh-ed25519 <base64>`): the right shape, 32 bytes of <n>."""
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([n]) * 32
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


P384 = "ecdsa-sha2-nistp384 " + base64.b64encode(   # the same for ECDSA P-384: an uncompressed point
    b"\x00\x00\x00\x13ecdsa-sha2-nistp384\x00\x00\x00\x08nistp384\x00\x00\x00a\x04" + bytes([5]) * 96).decode()
KEY, KEY2 = ed25519(1), ed25519(2)   # a dispatcher slot's key read back: one slot's, the other's
WKEY, HOSTK = ed25519(3), ed25519(4)   # a pool's: the dispatcher's worker key, a worker's host key


class RefreshMore(bakery.RefreshBase):

    # ---- a same-identity swap cut off, and the next run ---------------------------------------------------------

    def swapped_twice(self):
        """hello-same made on image 1, swapped to image 2, then pinned back to 1: the next refresh_all is a swap."""
        self.enable("hello-same")
        self.run_it()
        self.run_it()
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
        return self.disk_of()   # image 2's disk: the one that must run after a cut-off

    def disk_of(self, v=SAME):
        return self.vm(v)["cfg"]["scsi0"].split(",")[0]

    def killed_at(self, at=lambda argv, data: False, on_write=lambda state: False, sigterm=False):
        """refresh_all in a forked child that dies like SIGKILL (os._exit: no except, no finally) just before the
        first call <at>(argv, stdin) matches, or before guests.json is written with <on_write>(state) true."""
        pid = os.fork()
        if pid == 0:   # the child: never returns into the test runner
            try:
                real_run, real_write = pk.subprocess.run, pk.write_json

                def run(argv, *a, **kw):
                    data = kw.get("input") or ""
                    if at(" ".join(map(str, argv)), data if isinstance(data, str) else data.decode("utf-8", "replace")):
                        os._exit(137)
                    return real_run(argv, *a, **kw)

                def write(path, state):
                    if path == pk.guests_path() and on_write(state):
                        os._exit(137)
                    return real_write(path, state)
                pk.subprocess.run = run
                real_capped = pk.run_capped

                def capped(argv, input, timeout, limit=pk.OUTPUT_MAX):   # pct exec's output, bounded: same kill point
                    if at(" ".join(map(str, argv)), input or ""):
                        os._exit(137)
                    return real_capped(argv, input, timeout, limit)
                pk.run_capped = capped
                pk.write_json = write
                if sigterm:
                    signal.signal(signal.SIGTERM, pk.stopped)
                with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                    pk.refresh_all(self.tree, NOW)
            finally:
                os._exit(0)   # the run ended, however, without reaching the kill
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 137, "killed where planted")

    def resume(self):
        """The next run after a cut-off: returns (failures, output, the calls it made)."""
        before = len(self.calls())
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW)
        return fails, out.getvalue(), self.calls()[before:]

    def assert_put_back(self, disk, fails, out, how):
        self.assertEqual(fails, 1, out)
        g = self.vm(SAME)
        self.assertEqual((self.disk_of(), g["status"]), (disk, "running"), "image 2's disk back, running")
        self.assertEqual(self.node()["images_of"][disk], IMG2)
        self.assertNotIn("swap", self.guests()["hello-same"], "the marker cleared")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2, "not taken as up to date")
        self.assertIn(f"a refresh of VM {SAME} onto {IMG1}", self.posts[-1][1])
        self.assertIn(how, self.posts[-1][1])
        self.assertTrue(self.posts[-1][0], "an alert")
        self.assertNotIn("The guest that ran before still runs", self.posts[-1][1])

    def test_after_a_cut_off_put_back_the_next_run_swaps_once(self):
        self.swapped_twice()
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/status/start" in argv)
        self.resume()
        fails, out, c = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertEqual(c.count(IMPORT), 1, "one swap")
        self.assertEqual(self.node()["images_of"][self.disk_of()], IMG1)
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)

    def test_killed_while_ha_was_stopping_it_is_kept_running(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/status/shutdown" in argv)
        self.node(ha={f"vm:{SAME}": "stopped"})   # HA has the request, and hasn't got to it yet
        self.failing("get /cluster/ha/resources")
        fails, out, _ = self.resume()
        self.assertEqual(fails, 1, out)
        self.assertIn("whether HA is stopping it wasn't read or put right (CalledProcessError)", self.posts[-1][1])
        self.assertIn("swap", self.guests()["hello-same"], "the marker stays: the next run tries again")
        fails, out, c = self.resume()
        self.assert_put_back(disk, fails, out, f"{disk} was still in place; HA, still asked to stop it, was asked to "
                                               "keep it running")
        self.assertEqual(self.node()["ha"], {f"vm:{SAME}": "started"})
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", c)
        self.assertNotIn(f"qemu/{SAME}/status/start", c)

    def test_killed_mid_put_back_after_a_stop_is_put_back_by_the_next_run(self):
        # SIGTERM mid-swap, then SIGKILL (TimeoutStopSec, a reboot) before the put-back finished
        disk = self.swapped_twice()
        self.node(sigterm_on="mountpoint -q /srv/data")
        self.killed_at(at=lambda argv, data: f"--scsi0 {disk},discard=on" in argv, sigterm=True)
        self.node(sigterm_on="")
        new = self.disk_of()
        self.assertNotEqual(new, disk)
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, "is back")

    def assert_stopped_on(self, disk, *says):
        self.assertEqual((self.disk_of(), self.vm(SAME)["status"]), (disk, "running"), "the put-back finished")
        self.assertNotIn("swap", self.guests()["hello-same"], "the marker cleared")
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest refresh stopped at hello-same: systemd stopped the run", text)
        for s in says:
            self.assertIn(s, text)

    def import_past_its_limit(self, node):
        """hello-same on <node>, its swap's import (15 s) cut off at 1 s: the old disk back in the same run."""
        self.tree["launch-templates"]["hello-same"]["node"] = node
        disk = self.swapped_twice()
        self.patch("IMPORT_LIMIT", 1)
        self.node(import_hang=15)
        fails, out, c = self.resume()
        self.assertEqual(fails, 1, out)
        with open(os.path.join(self.d, "importing"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)   # raises while the import's qemu-img still runs
        self.assertEqual((self.disk_of(), self.vm(SAME)["status"]), (disk, "running"), out)
        self.assertNotIn("swap", self.guests()["hello-same"], "put back at once: the marker cleared")
        (left,) = self.node()["strays"][node]
        self.assertIn(f"hello-same not refreshed (import): {IMG1}'s import into VM {SAME} on {node} stopped after 1 s. "
                      f"{left} there is named for it but in no config", self.posts[-1][1])
        self.assertIn(f"`pvesm free {left}`", self.posts[-1][1])
        self.assertNotIn("hello-same", self.holds(), "tried again")
        return c

    def test_an_import_past_its_limit_is_stopped_whole_and_the_old_disk_put_back(self):
        c = self.import_past_its_limit(LOCAL)
        self.assertNotIn(" timeout -k ", c, "no ssh to this node")

    def test_an_import_past_its_limit_on_another_node_is_stopped_there(self):
        c = self.import_past_its_limit(OTHER)
        self.assertRegex(c, rf"\nssh .*root@{OTHER} timeout -k 15 1 pvesh set "
                            rf"/nodes/{OTHER}/qemu/{SAME}/config --scsi0 ")

    def test_a_255_is_the_import_limits_only_once_it_has_passed(self):
        # over ssh, timeout's own KILL is the ssh client's 255, and so is a pvesh that fails
        self.patch("run_on", mock.Mock(side_effect=subprocess.CalledProcessError(255, "ssh")))
        with self.assertRaises(subprocess.CalledProcessError):
            pk.pvesh_group(OTHER, "set", "/x", limit=900)
        with self.assertRaises(subprocess.TimeoutExpired):
            pk.pvesh_group(OTHER, "set", "/x", limit=0)

    def test_a_stop_during_an_import_that_passes_its_limit_says_a_disk_may_be_left(self):
        def past_it(*a, **kw):
            os.kill(os.getpid(), signal.SIGTERM)
            raise subprocess.TimeoutExpired("pvesh", 900)
        self.patch("pvesh_group", past_it)
        g = mock.Mock(vmid=SAME, node=LOCAL)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with self.assertRaises(pk.BuildFailed) as cm:
                pk.import_root(g, IMG1, {})
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertIn(f"{IMG1}'s import into VM {SAME} on {LOCAL} stopped after 900 s. A half-made disk may be left",
                      cm.exception.detail)
        g.unreferenced.assert_not_called()

    def test_a_stop_during_the_import_waits_for_its_end_then_puts_the_old_disk_back(self):
        # Raised at once it would kill only the ssh or the timeout here, and the put-back would meet the config lock
        disk = self.swapped_twice()
        unused, before, seen = self.unused(), len(self.calls()), []
        real = pk.pvesh_group
        self.patch("pvesh_group", lambda *a, **kw: seen.append(signal.getsignal(signal.SIGINT)) or real(*a, **kw))
        sigint = signal.getsignal(signal.SIGINT)
        self.stopped_at("import-from")
        self.assertEqual(self.calls()[before:].count(IMPORT), 1, "the import ran to its end")
        self.assert_stopped_on(disk)
        self.assertEqual(self.unused(), unused, "the new disk deleted")
        self.assertEqual(seen, [signal.SIG_IGN], "a Ctrl-C can't cut it off either")
        self.assertEqual(signal.getsignal(signal.SIGINT), sigint, "and works again after it")

    def test_a_stop_during_the_put_back_after_a_failure_ends_the_run_once_its_done(self):
        disk = self.swapped_twice()
        self.node(fail=[f"{SAME}|mountpoint -q /srv/data"])   # the new disk's health check: an ordinary failure
        self.stopped_at(f"--scsi0 {disk},discard=on")   # the put-back's own swap
        self.assert_stopped_on(disk, "didn't pass in 2 tries")

    def test_a_stop_as_the_put_back_begins_doesnt_skip_it(self):
        disk = self.swapped_twice()
        self.node(fail=[f"{SAME}|mountpoint -q /srv/data"])
        self.stopped_at(line="hello-same: refresh failed (")
        self.assert_stopped_on(disk, "didn't pass in 2 tries")

    def test_a_stop_during_a_resume_ends_the_run_once_its_done(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/status/start" in argv)
        self.stopped_at(f"--scsi0 {disk},discard=on")
        self.assert_stopped_on(disk, f"a refresh of VM {SAME} onto {IMG1}", "was cut off")

    def test_a_cut_off_swap_is_put_back_outside_its_window_and_when_disabled(self):
        # NOW is 12:00: a guest whose window is 03:00-04:00 would wait until 03:00 tomorrow, down all that time
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/status/start" in argv)
        lt = self.tree["launch-templates"]["hello-same"]
        lt["refreshWindow"], lt["enabled"] = "03:00-04:00", False
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, "is back")
        fails, out, c = self.resume()
        self.assertEqual((fails, c.count(f"qemu/{SAME}/")), (0, 0), "then left to its window and enabled as before")

    def test_killed_mid_put_back_after_the_old_disk_is_back_deletes_the_new_one(self):
        disk = self.swapped_twice()
        self.node(sigterm_on="mountpoint -q /srv/data")
        new = []
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/config --delete unused" in argv and not new.append(1),
                       sigterm=True)   # restore_identity's delete of the new disk: scsi0 is the old one again
        self.node(sigterm_on="")
        self.assertEqual(self.disk_of(), disk)
        unused = [v for k, v in self.vm(SAME)["cfg"].items() if k.startswith("unused")]
        self.assertEqual(len(unused), 2, "the rollback and the untested disk")
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, f"{disk} was still in place")
        self.assertEqual(len([k for k in self.vm(SAME)["cfg"] if k.startswith("unused")]), 1, "only the rollback")

    def test_the_units_give_a_put_back_its_worst_case(self):
        # The put-back's worst case covers an import a stop waits for, two shutdowns, the agent's wait and the
        # registration (a unit's TimeoutStopSec must be at least PUT_BACK_WORST)
        self.assertGreaterEqual(pk.PUT_BACK_WORST,
                                pk.IMPORT_LIMIT + 30 + 2 * (pk.SHUTDOWN_TIMEOUT + 60) + pk.AGENT_WAIT)

    def failing(self, match, times=1):
        """pvebakery's subprocess.run fails (exit 255, as pvesh does) the next <times> calls whose argv has <match>."""
        real = pk.subprocess.run
        left = [times]

        def run(argv, *a, **kw):
            if left[0] and match in " ".join(map(str, argv)):
                left[0] -= 1
                err = "unable to apply: planted failure"
                if kw.get("check"):
                    raise subprocess.CalledProcessError(255, argv, "", err)
                return subprocess.CompletedProcess(argv, 255, "" if kw.get("text") else b"",
                                                   err if kw.get("text") else err.encode())
            return real(argv, *a, **kw)
        p = mock.patch.object(pk.subprocess, "run", run)
        p.start()
        self.addCleanup(p.stop)

    def test_a_stop_whose_put_back_fails_says_both_and_ends_the_run(self):
        # The put-back's failure must not replace the stop, and refresh_all must not go on with SIGTERM ignored
        disk = self.swapped_twice()
        self.node(sigterm_on="mountpoint -q /srv/data")
        self.failing(f"--scsi0 {disk},discard=on", times=-1)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with redirect_stdout(io.StringIO()), self.assertRaises(pk.BuildFailed) as cm:
                pk.refresh_all(self.tree, NOW)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        post = self.posts[-1]
        self.assertTrue(post[0])
        self.assertIn("guest refresh stopped at hello-same: systemd stopped the run", post[1])
        self.assertIn(f"may be down: the new disk failed and putting {disk} back failed too", post[1])
        self.assertIn("swap", self.guests()["hello-same"], "the marker stays: the next run puts it back")

    def test_a_failed_note_after_a_good_swap_warns_and_never_swaps_again(self):
        # The note's pvesh set failing after a good swap is a warning: guests.json records the new image
        self.swapped_twice()
        self.failing(f"qemu/{SAME}/config --description")
        fails, out, _ = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertIn(f"hello-same refreshed: VM {SAME} runs {IMG1}", self.posts[-1][1])
        self.assertIn("its image note not done", self.posts[-1][1])
        self.assertFalse(self.posts[-1][0], "a ✅, not an alert")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)
        fails, out, c = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertNotIn("import-from", c, "no second swap")
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", c)
        self.assertIn("pvebakery-image: img-hello-1.0.0-1", self.vm(SAME)["cfg"]["description"], "written now")

    def test_an_old_disk_that_wont_delete_yet_is_deleted_by_the_next_run(self):
        # An audit's clone can hold the disk: the delete is retried, never a second swap
        self.swapped_twice()   # image 1's disk is the rollback (unused0); the swap back to 1 drops it
        first = next(v for k, v in self.vm(SAME)["cfg"].items() if k.startswith("unused"))
        self.failing(f"qemu/{SAME}/config --delete unused")
        fails, out, _ = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertIn("old root disks not done", self.posts[-1][1])
        self.assertIn(first, self.guests()["hello-same"]["drop"], "recorded for the next run")
        self.assertIn(first, [v for k, v in self.vm(SAME)["cfg"].items() if k.startswith("unused")])
        fails, out, c = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertNotIn("import-from", c)
        self.assertNotIn(first, [v for k, v in self.vm(SAME)["cfg"].items() if k.startswith("unused")], "deleted now")
        self.assertNotIn("drop", self.guests()["hello-same"])
        self.assertEqual([e[0] for e in self.exports()].count(first), 1, "its journal exported once, not per retry")

    # ---- a detached volume no refresh recorded is never deleted ----------------------------------------------------

    def unused(self):
        return sorted(v for k, v in self.vm(SAME)["cfg"].items() if k.startswith("unused"))

    def detach_data(self):
        """By hand (root), as an operator looking at a disk would: the data volume off scsi1, left as unused7."""
        st = self.node()
        cfg = st["vms"][str(SAME)]["cfg"]
        vol = cfg.pop("scsi1").split(",")[0]
        cfg["unused7"] = vol
        self.node(st)
        return vol

    def test_a_swap_drops_only_the_old_root_disk_it_recorded_never_a_volume_detached_by_hand(self):
        second = self.swapped_twice()   # image 2's disk runs; image 1's is the rollback guests.json recorded
        (first,) = self.unused()
        self.assertEqual(self.guests()["hello-same"]["previous"]["disk"], first)
        data = self.detach_data()
        fails, out, _ = self.resume()   # swapped onto image 1 again: a third root disk
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.unused(), sorted([second, data]), "the recorded rollback dropped, the detached volume "
                                                                "kept beside the new rollback")
        self.assertEqual([e[0] for e in self.exports()], [first], "only the old root disk's journal exported")
        self.assertNotIn("drop", self.guests()["hello-same"], "nothing left to try again: never recorded as a drop")
        ok = self.posts[-1]
        self.assertFalse(ok[0], "a ✅, not an alert")
        self.assertIn(f"hello-same refreshed: VM {SAME} runs {IMG1}", ok[1])
        self.assertIn(f"{data} left detached", ok[1])
        self.assertIn(f"{data} left detached", out)
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG2
        fails, out, _ = self.resume()   # and at every later swap
        self.assertEqual(fails, 0, out)
        self.assertEqual(len(self.unused()), 2, "one rollback and the detached volume")
        self.assertIn(data, self.unused())
        self.assertNotIn(second, self.unused(), "the rollback before this one dropped as ever")
        self.assertNotIn(data, [e[0] for e in self.exports()])

    def test_a_swap_drops_a_disk_still_pending_from_the_swap_before_and_keeps_a_detached_volume(self):
        second = self.swapped_twice()
        (first,) = self.unused()
        data = self.detach_data()
        self.failing(f"qemu/{SAME}/config --delete unused")   # an audit's clone holds image 1's disk
        fails, out, _ = self.resume()
        self.assertEqual(fails, 0, out)
        self.assertEqual(list(self.guests()["hello-same"]["drop"]), [first], "pending; the detached volume isn't")
        self.assertEqual(self.unused(), sorted([first, second, data]))
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG2
        fails, out, c = self.resume()   # a swap, not the up-to-date pass: the pending drop and the rollback both go
        self.assertEqual(fails, 0, out)
        self.assertEqual(c.count(IMPORT), 1, "a swap")
        self.assertEqual(len(self.unused()), 2, "the new rollback and the detached volume")
        self.assertIn(data, self.unused())
        self.assertNotIn(first, self.unused())
        self.assertNotIn(second, self.unused())
        self.assertNotIn("drop", self.guests()["hello-same"])
        self.assertEqual(sorted(e[0] for e in self.exports()), sorted([first, second]), "each exported once")

    def cut_off_with_the_new_disk_detached(self):
        """A swap onto image 1 stopped mid-way and killed in its put-back, between the old disk going back as scsi0
        and the new disk's delete: returns (the disk that runs, the rollback, the swap's untested disk), the last two
        both unusedN."""
        disk = self.swapped_twice()
        (first,) = self.unused()
        self.node(sigterm_on="mountpoint -q /srv/data")
        hit = []
        self.killed_at(at=lambda argv, data: f"qemu/{SAME}/config --delete unused" in argv and not hit.append(1),
                       sigterm=True)
        self.node(sigterm_on="")
        self.assertEqual(self.disk_of(), disk)
        (new,) = [v for v in self.unused() if v != first]
        return disk, first, new

    def test_a_cut_off_swap_keeps_a_data_volume_detached_since_and_deletes_the_new_disk(self):
        disk, first, new = self.cut_off_with_the_new_disk_detached()
        data = self.detach_data()   # between the cut-off and the next run
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, f"{disk} was still in place")
        self.assertEqual(self.unused(), sorted([first, data]), "the swap's new disk deleted, nothing else")

    def test_a_cut_off_swap_whose_marker_lists_no_disks_deletes_nothing(self):
        # a marker an earlier release wrote: which detached volume is the swap's can't be told, so none is deleted
        disk, first, new = self.cut_off_with_the_new_disk_detached()
        st = self.guests()
        del st["hello-same"]["swap"]["disks"]
        pk.write_json(pk.guests_path(), st)
        data = self.detach_data()
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, f"{disk} was still in place")
        self.assertEqual(self.unused(), sorted([first, new, data]))
        self.assertIn(f"{', '.join(sorted([new, data]))} left detached", out)

    def test_an_up_to_date_vm_with_a_longer_images_note_gets_its_own(self):
        self.swapped_twice()
        self.resume()   # on image 1 now
        st = self.node()
        st["vms"][str(SAME)]["cfg"]["description"] = "pvebakery-image: img-hello-1.0.0-12"
        self.node(st)
        self.resume()
        self.assertEqual(self.vm(SAME)["cfg"]["description"], "pvebakery-image: img-hello-1.0.0-1")

    # ---- the journal export before a disk or slot goes, and its prune --------------------------------------------

    def exports(self):
        return [j[1:] for j in self.node().get("journals", []) if j[0] == "--export-journal"]

    def test_two_slots_export_the_journal_of_the_slot_they_destroy_first(self):
        self.enable("hello")
        self.run_it()
        self.run_it()   # 9002 active, 9001 stopped for rollback: nothing destroyed yet
        self.assertEqual(self.exports(), [])
        self.run_it()   # 9001 destroyed for build 3: its journal first
        self.assertEqual(self.exports(), [["local-zfs:vm-9001-disk-0", "hello", "img-hello-1.0.0-1"]],
                         "the image from its note, the template's name")
        c = self.calls()
        export = c.index("pvebakery-vm-audit --export-journal local-zfs:vm-9001-disk-0")
        self.assertLess(export, c.index(f"delete /nodes/{OTHER}/qemu/9001"), "before the destroy")
        self.assertIn(f"root@{OTHER} /", c[:export].rsplit("ssh ", 1)[1], "on the guest's node, over the pinned SSH")
        self.assertEqual(self.vm(9001)["image"], IMG3)
        self.assertEqual([p for p in self.posts if p[0]], [], "no alert")

    def test_same_identity_exports_the_journal_of_the_old_disk_it_drops(self):
        self.enable("hello-same")
        self.run_it()
        first_disk = self.disk_of()
        self.run_it()   # swapped: the first disk is the rollback, nothing dropped
        self.assertEqual(self.exports(), [])
        self.run_it()   # build 3: the first disk dropped, its journal first
        self.assertEqual(self.exports(), [[first_disk, "hello-same", "img-hello-1.0.0-1"]],
                         "the image guests.json recorded for that disk")
        c = self.calls()
        self.assertLess(c.index(f"--export-journal {first_disk}"), c.index("--delete unused0"))
        self.assertEqual([p for p in self.posts if p[0]], [])

    def test_a_failed_export_alerts_once_and_the_refresh_goes_on(self):
        self.enable("hello", "hello-same")
        self.run_it()
        self.run_it()
        self.node(journal_fail="pvebakery-vm-audit: export-journal: RuntimeError: guestfish exit 1: no journal")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        alerts = [t for a, t in self.posts if a]
        self.assertEqual(len(alerts), 2, alerts)   # one per guest's export, nothing else
        self.assertIn(f":warning: hello: the journal of VM 9001's local-zfs:vm-9001-disk-0 (img-hello-1.0.0-1) "
                      f"on {OTHER} wasn't exported before its destroy: pvebakery-vm-audit: export-journal: "
                      "RuntimeError: guestfish exit 1: no journal. The refresh went ahead without it.", alerts)
        self.assertTrue(any(t.startswith(":warning: hello-same:") and "old root disk was dropped" in t for t in alerts))
        self.assertEqual(self.vm(9001)["image"], IMG3, "destroyed and made again")
        self.assertEqual(len([k for k in self.vm(SAME)["cfg"] if k.startswith("unused")]), 1, "dropped all the same")
        self.assertIn(f"hello refreshed: VM 9001 runs {IMG3}", " ".join(t for a, t in self.posts if not a))

    def test_an_export_over_the_cap_is_a_failed_export(self):
        self.enable("hello")
        self.run_it()
        self.run_it()
        self.node(journal_fail="pvebakery-vm-audit: export-journal: RuntimeError: more than the 1024 MiB cap; "
                               "nothing kept")
        self.assertEqual(self.run_it()[0], 0)
        alerts = [t for a, t in self.posts if a]
        self.assertEqual(len(alerts), 1)
        self.assertIn("more than the 1024 MiB cap; nothing kept. The refresh went ahead without it.", alerts[0])
        self.assertIsNotNone(self.vm(9002), "the active slot untouched")

    def test_an_export_that_hangs_is_given_up_and_the_refresh_goes_on(self):
        self.enable("hello")
        self.run_it()
        self.run_it()
        real = pk.node_run

        def hang(node, argv, timeout):
            if "--export-journal" in argv:
                raise subprocess.TimeoutExpired(argv, timeout)
            return real(node, argv, timeout)
        self.patch("node_run", hang)
        self.assertEqual(self.run_it()[0], 0)
        alerts = [t for a, t in self.posts if a]
        self.assertEqual(len(alerts), 1)
        self.assertIn("TimeoutExpired", alerts[0])

    def test_a_dropped_disk_whose_image_isnt_recorded_is_still_exported(self):
        self.enable("hello-same")
        self.run_it()
        self.run_it()
        g = self.guests()
        # a drop an earlier swap left pending without its image (the disk wasn't its `previous`), and no `previous`
        g["hello-same"]["previous"] = None
        g["hello-same"]["drop"] = {f"local-zfs:vm-{SAME}-disk-0": {"image": None, "exported": False}}
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(g, f)
        self.run_it()
        self.assertEqual(self.exports(), [[f"local-zfs:vm-{SAME}-disk-0", "hello-same", f"unknown-vm-{SAME}-disk-0"]])
        self.assertNotIn(f"local-zfs:vm-{SAME}-disk-0", self.unused(), "dropped")

    def test_an_old_root_disk_guests_json_never_recorded_is_left_detached(self):
        # a guests.json that lost its `previous` (or one from before it held the disk): the rollback can't be told
        # from a volume detached by hand, so it's neither exported nor deleted, and the ✅ names it
        self.enable("hello-same")
        self.run_it()
        self.run_it()
        g = self.guests()
        g["hello-same"]["previous"] = None
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(g, f)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.exports(), [])
        self.assertIn(f"local-zfs:vm-{SAME}-disk-0", self.unused())
        self.assertEqual(len(self.unused()), 2, "and the new rollback")
        ok = [t for a, t in self.posts if not a and "hello-same refreshed" in t][-1]
        self.assertIn(f"local-zfs:vm-{SAME}-disk-0 left detached", ok)
        self.assertEqual([t for a, t in self.posts if a], [], "no alert")

    def test_a_half_made_slot_is_destroyed_without_an_export(self):
        self.enable("hello")
        self.node(fail=["9001|systemctl is-active -q hello.service"])
        self.run_it()
        self.assertIsNone(self.vm(9001))
        self.assertEqual(self.exports(), [], "a slot that never ran has nothing worth keeping")

    def test_a_leftover_slot_without_a_root_disk_is_destroyed_without_an_export(self):
        self.enable("hello")
        self.run_it()
        self.run_it()   # 9002 active, 9001 stopped
        st = self.node()
        del st["vms"]["9001"]["cfg"]["scsi0"]   # as a creation whose import failed, and whose destroy failed too
        self.node(st)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.exports(), [])
        self.assertEqual(self.vm(9001)["image"], IMG3, "destroyed and made again")

    def test_the_journal_prune_stays_inside_distributions_budget(self):
        self.patch("DISTRIBUTE_BUDGET", -1)
        out = []
        pk.distribute(self.tree, log=out.append)
        self.assertNotIn(["--prune-journals"], self.node().get("journals", []))

    def test_the_lifecycle_prunes_exported_journals_on_every_node(self):
        self.run_it()
        prunes = [j for j in self.node()["journals"] if j == ["--prune-journals"]]
        self.assertGreaterEqual(len(prunes), 2, "here and on node2")
        self.assertRegex(self.calls(), rf"root@{OTHER} \S+/pvebakery-vm-audit --prune-journals")

    def test_a_failed_journal_prune_doesnt_fail_distribution(self):
        self.node(prune_fail=True)
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertTrue(any("journals not pruned: pvebakery-vm-audit: prune-journals: PermissionError" in line
                            for line in out), out)

    # ---- pins --------------------------------------------------------------------------------------------------

    def test_a_pin_rolls_back_through_a_pr(self):
        self.enable("hello")
        self.run_it()
        self.run_it()   # 9002 runs 1.0.0-2
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(self.vm(9001)["image"], IMG1)
        self.assertEqual(self.vm(9001)["status"], "running")

    def test_a_pin_to_a_build_whose_recipe_version_is_gone_still_has_its_disk_size(self):
        # The disk size comes from the image's manifest, so a pin to a build whose recipe version file was deleted
        # still refreshes
        self.enable("hello")
        self.run_it()
        self.run_it()   # 9002 runs 1.0.0-2
        gib = self.tree["recipes"]["hello"]["1.0.0"]["rootDiskGiB"]
        mf = os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")
        with open(mf, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["rootDiskGiB"], gib, "recorded at build time")
        del self.tree["recipes"]["hello"]["1.0.0"]   # the version file deleted since
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        before = len(self.calls())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0, out.getvalue())
        self.assertEqual((self.vm(9001)["image"], self.vm(9001)["status"]), (IMG1, "running"))
        self.assertIn(f"qemu/9001/resize --disk scsi0 --size {gib}G", self.calls()[before:])

    def test_a_pin_to_an_old_build_without_its_disk_size_or_recipe_is_a_clear_failure(self):
        self.enable("hello")
        self.run_it()
        self.run_it()
        mf = os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")
        with open(mf, encoding="utf-8") as f:
            m = json.load(f)
        del m["rootDiskGiB"]   # a manifest written without the disk size
        with open(mf, "w", encoding="utf-8") as f:
            json.dump(m, f)
        del self.tree["recipes"]["hello"]["1.0.0"]
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 1)
        self.assertIn(f"guest hello not refreshed (disk): {IMG1}: no root disk size", self.posts[-1][1])
        self.assertEqual(self.vm(9002)["status"], "running", "the guest that runs now is untouched")

    def test_refresh_never_destroys_a_vm_that_isnt_ours(self):
        self.enable("hello")
        self.node(others=[{"type": "qemu", "vmid": 9001, "node": OTHER, "tags": "prod", "name": "x"}])
        self.run_it()
        self.assertNotIn(f"delete /nodes/{OTHER}/qemu/9001", self.calls())

    # ---- a dispatcher's launch: secrets, files, a launch command, a key read back, the handover ----------------------

    RULE = "hello-prefer-node2"
    APPLY = ("/usr/local/sbin/apply-keys", "--force")   # hooks.after_readback: what renders a key read back

    def dispatcher(self, rule=False):
        """hello-dispatcher (two slots 9051/9052: renamed secrets, files, a launch command, a key read back, its own
        MAC per slot, a bigger disk than its recipe's, a handover check) enabled, with its pipeline (built on its
        infrastructure's preferred node2); rule: its HA rule made (in_rule), else
        none. Returns the secrets directory."""
        sec = os.path.join(self.d, "secrets")
        os.makedirs(os.path.join(sec, "pool"), exist_ok=True)
        for name, v in (("hello-dispatcher-token", "s3cr3t-token"), ("pool/dispatcher-key", "PRIVATE-KEY"),
                        ("git-example-com.pub", KEY + " root@git\n")):
            with open(os.path.join(sec, name), "w", encoding="utf-8") as f:
                f.write(v)
        self.patch("SECRETS_DIR", sec)
        self.patch("AFTER_READBACK", self.APPLY)
        self.tree["pipelines"]["hello-files"] = dict(bakery.tree()["pipelines"]["hello-files"], enabled=True)
        cache = self.remote(bakery.OTHER)   # the parent, as `cache` left it on the preferred build node
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, bakery.VM_PARENT["file"]), "wb") as f:   # the index's: each build hashes it
            f.write(b"PARENT")
        self.enable("hello-dispatcher")
        lt = self.tree["launch-templates"]["hello-dispatcher"]
        lt.pop("haRule")
        if rule:
            self.in_rule()
        self.node(reads={"/etc/hello/pool-key.pub": KEY2 + " pool-key@hello-disp\n"})
        return sec

    def in_rule(self, resources="ct:9012,vm:9003"):
        """hello-dispatcher's slots in a hand-made node-affinity rule."""
        self.tree["launch-templates"]["hello-dispatcher"]["haRule"] = self.RULE
        self.node(rules={self.RULE: {"rule": self.RULE, "type": "node-affinity", "resources": resources,
                                     "nodes": f"{OTHER}:2,node3:1", "digest": "d1"}})

    def rule_members(self):
        return self.node()["rules"][self.RULE]["resources"]

    def build(self):
        return self.run_it("hello-files")

    def test_guest_name_names_the_vm_and_its_key_nothing_else(self):
        sec = self.dispatcher()
        self.tree["launch-templates"]["hello-dispatcher"].pop("guestName")
        active = os.path.join(sec, "hello-pool-active.pub")
        self.build()
        self.assertEqual(self.vm(9051)["name"], "hello-dispatcher-9051", "no guestName: the template's name")
        with open(active, encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY2 + " hello-dispatcher-9051\n")
        self.tree["launch-templates"]["hello-dispatcher"]["guestName"] = "hi-there"
        self.node(reads=dict(self.node()["reads"], **{"/etc/hello/pool-key.pub": KEY + " pool-key@x\n"}))
        self.build()   # build 2: the new slot (its own key) gets the new name; the retired one keeps its old name
        self.assertEqual((self.vm(9052)["name"], self.vm(9051)["name"]), ("hi-there-9052", "hello-dispatcher-9051"))
        self.assertEqual(self.vm(9052)["tags"], "pvebakery-guest;lt-hello-dispatcher", "the tag is the template's")
        self.assertEqual(self.guests()["hello-dispatcher"]["active"], 9052, "and so is the state key")
        with open(active, encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY + " hi-there-9052\n")

    def test_a_dispatcher_like_launch_gets_its_secrets_files_command_and_key_back(self):
        sec = self.dispatcher()
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual(st["files"]["/etc/pvebakery/secrets/hello-dispatcher-token"], "s3cr3t-token")
        self.assertEqual(st["files"]["/etc/pvebakery/secrets/pool-key"], "PRIVATE-KEY", "under its `as` name")
        self.assertEqual((st["files"]["/etc/hello/dispatcher.conf"], st["modes"]["/etc/hello/dispatcher.conf"]),
                         ("pool = /etc/pvebakery/pool/workers\n", "644"))
        self.assertEqual(st["modes"]["/etc/pvebakery/secrets/hello-dispatcher-token"], "600")
        self.assertEqual(st["files"]["/etc/ssh/ssh_known_hosts"], "git.example.com " + KEY + "\n",
                         "a known_hosts line, without the key's comment")
        self.assertTrue(any("systemctl restart hello.service" in sc for _, sc in st["scripts"]))
        with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY2 + " hello-disp-9051\n", "the guest's key, in a fixed shape")
        (call,), = [st["systemd_run"]]
        self.assertIn(" ".join(self.APPLY), " ".join(call), "the after-readback hook re-applied")
        self.assertIn("--net0 virtio=00:00:5E:00:53:51,bridge=", self.calls(), "slot 9051's own MAC")
        self.assertIn("qemu/9051/resize --disk scsi0 --size 8G", self.calls(), "the template's bigger disk")
        for v in ("s3cr3t-token", "PRIVATE-KEY"):
            self.assertNotIn(v, self.calls() + json.dumps(st["scripts"]) + out)
        self.build()   # build 2: the other slot, its own MAC; the same key read back changes nothing
        self.assertIn("--net0 virtio=00:00:5E:00:53:52,bridge=", self.calls())
        self.assertEqual(len(self.node()["systemd_run"]), 1, "no re-apply when the key didn't change")

    def test_a_retire_that_fails_after_the_swap_says_so_and_records_the_new_slot(self):
        self.dispatcher()
        self.build()                       # 9051 active

        def boom(g):
            raise subprocess.CalledProcessError(1, "pvesh")
        self.patch("Guest", type("G", (pk.Guest,), {"retire": boom}))
        self.build()                       # 9052 made; retiring 9051 fails
        self.assertEqual(self.guests()["hello-dispatcher"]["active"], 9052, "the new slot is recorded as active")
        msg = [t for _, t in self.posts if "retir" in t][-1]
        self.assertIn("VM 9052 runs", msg)
        self.assertIn("ha-manager set vm:9051 --state stopped", msg)
        self.assertIn("as root", msg, "and what to do once it's out of HA")
        self.assertNotIn("The guest that ran before still runs", msg)

    def test_a_stop_during_the_retire_ends_the_run_not_counted_as_a_retire_failure(self):
        self.dispatcher()
        self.build()                       # 9051 active

        def stopped(g):
            raise pk.BuildFailed("stopped", "signal", "systemd stopped the run")
        self.patch("Guest", type("G", (pk.Guest,), {"retire": stopped}))
        self.build()                       # build 2: 9052 made, then the stop arrives during 9051's retire
        posts = [t for _, t in self.posts]
        self.assertTrue(any("guest refresh stopped at hello-dispatcher" in t for t in posts), posts[-3:])
        self.assertFalse(any("(retire)" in t for t in posts), "not reported as a retire failure")

    def test_a_template_file_change_reaches_the_running_guest_without_a_new_slot(self):
        self.dispatcher()
        self.build()
        n = len(self.calls().splitlines())
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        self.assertNotIn("guest exec", "\n".join(self.calls().splitlines()[n:]), "unchanged: nothing written")
        self.tree["launch-templates"]["hello-dispatcher"]["files"].append({"path": "/etc/hello/mode",
                                                                           "content": "live\n"})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        st = self.node()
        self.assertEqual((st["files"]["/etc/hello/mode"], st["modes"]["/etc/hello/mode"]), ("live\n", "644"))
        self.assertIsNone(self.vm(9052), "no new slot")

    def test_a_key_read_back_that_isnt_one_ed25519_key_fails_the_slot_and_keeps_the_old_one(self):
        sec = self.dispatcher()
        with open(os.path.join(sec, "hello-pool-active.pub"), "w", encoding="utf-8") as f:
            f.write(KEY + " old\n")
        for bad in (KEY2 + "\n" + KEY + "\n", "ssh-rsa AAAAB3NzaC1yc2E x", "ssh-ed25519 AAAA",
                    'restrict,command="x" ' + KEY2):
            self.node(reads={"/etc/hello/pool-key.pub": bad})
            _rc, out = self.build()
            self.assertIn("isn't one ed25519 public key", out)
            self.assertIsNone(self.vm(9051), "the half-made slot is removed")
            with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
                self.assertEqual(f.read(), KEY + " old\n")
            self.assertFalse(self.node().get("systemd_run"))

    def test_a_key_read_back_is_of_the_type_its_template_names(self):
        sec = self.dispatcher()
        self.tree["launch-templates"]["hello-dispatcher"]["readBack"][0]["type"] = "ecdsa-p384"
        for bad in (KEY2, P384.replace("nistp384", "nistp256", 1)):
            self.node(reads={"/etc/hello/pool-key.pub": bad + " k@x\n"})
            _rc, out = self.build()
            self.assertIn("isn't one ecdsa-p384 public key", out)
            self.assertIsNone(self.vm(9051), "the half-made slot is removed")
        self.node(reads={"/etc/hello/pool-key.pub": P384 + " k@x\n"})
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
            self.assertEqual(f.read(), P384 + " hello-disp-9051\n")

    def second_slot(self, rule=False, stopped=False, restarted=False, **node):
        """dispatcher with slot 9051 active on KEY2, then build 2 (slot 9052, its own key KEY) run with <node>;
        rule: its slots in an HA rule (in_rule); stopped: 9051 found stopped by build 2; restarted: and started
        again (by HA, say) while the new slot was made."""
        sec = self.dispatcher(rule)
        self.patch("HANDOVER_WAIT", 0)
        self.patch("HANDOVER_POLL", 0)
        self.patch("clock_hms", lambda: "16:40:07Z")
        self.build()                       # 9051 active
        self.node(reads=dict(self.node()["reads"], **{"/etc/hello/pool-key.pub": KEY + " pool-key@x\n"}),
                  systemd_run=[], **node)
        if stopped:
            st = self.node()
            st["vms"]["9051"]["status"] = "stopped"
            self.node(st)
        self.order = []
        apply_now, base, reapply = pk.apply_now, pk.Guest, pk.reapply

        def applied(names, log):
            self.order.append("apply")
            return apply_now(names, log)

        def exec_(g, script, timeout, step="exec"):
            if step == "handover":
                self.order.append(f"check {g.vmid}")
            return base.exec(g, script, timeout, step)

        def retire(g):
            self.order.append(f"retire {g.vmid}")
            return base.retire(g)

        def wait(g):
            self.order.append(f"wait {g.vmid}")
            return base.handover(g)

        def read_back(g):
            if restarted:
                st = self.node()
                st["vms"]["9051"]["status"] = "running"
                self.node(st)
            return base.read_back(g)

        def reapply_(log, names=None):
            self.order.append("reapply")
            return reapply(log, names)
        self.patch("reapply", reapply_)
        self.patch("apply_now", applied)
        self.patch("Guest", type("G", (base,), {"exec": exec_, "retire": retire, "handover": wait,
                                                  "read_back": read_back}))
        rc, out = self.build()
        return sec, rc, out

    def test_a_swap_applies_the_key_and_checks_the_new_slot_before_the_old_one_stops(self):
        # The old slot must not run on until the end of the run's re-apply: the key is applied and the new slot
        # checked before the old one stops
        sec, rc, out = self.second_slot()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.order, ["apply", "wait 9052", "check 9052", "retire 9051"],
                         "the hook renders the key, the new slot uses it, and only then does the old one stop")
        self.assertTrue(any("test -s /etc/hello/pool-key.pub" in sc for _, sc in self.node()["scripts"]))
        self.assertIn(" ".join(self.APPLY), " ".join(self.node()["systemd_run"][0]))
        self.assertEqual(len(self.node()["systemd_run"]), 1, "applied once, not again at the end of the run")
        with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY + " hello-disp-9052\n")
        self.assertEqual((self.vm(9051)["status"], self.guests()["hello-dispatcher"]["active"]), ("stopped", 9052))
        ok = [t for a, t in self.posts if not a and "hello-dispatcher refreshed" in t][-1]
        self.assertIn("handover: VM 9052's check passed 16:40:07Z, VM 9051 stopped 16:40:07Z", ok)

    def test_a_handover_check_that_never_passes_keeps_the_old_slot_and_its_key(self):
        sec, _rc, _out = self.second_slot(fail=["9052|test -s /etc/hello/pool-key.pub"])
        self.assertEqual(self.order, ["apply", "wait 9052", "check 9052", "reapply", "retire 9052"],
                         "the old slot is never stopped, and the hook gets its key back at once")
        self.assertEqual(self.vm(9051)["status"], "running")
        self.assertEqual(self.vm(9052)["status"], "stopped", "the new one is kept stopped for a look")
        self.assertEqual(self.guests()["hello-dispatcher"]["active"], 9051, "and the state still names the old one")
        with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY2 + " hello-disp-9051\n", "the old slot's key is back")
        runs = self.node()["systemd_run"]
        self.assertEqual(["--wait" in r for r in runs], [True, False], "one re-apply restores the old key")
        msg = [t for a, t in self.posts if a and "(handover)" in t][-1]
        self.assertIn("VM 9051 was never stopped and stays the active slot", msg)
        self.assertIn("Held", msg)
        self.assertEqual(self.holds()["hello-dispatcher"]["step"], "handover")

    def test_a_stopped_active_slot_has_nothing_to_hand_over(self):
        # No slot serves, so a handoverCheck that fails must not give the guest back to one that's stopped
        sec, rc, out = self.second_slot(stopped=True, fail=["9052|test -s /etc/hello/pool-key.pub"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.order, ["retire 9051", "reapply"], "no handover; the key applied at the run's end")
        self.assertEqual((self.vm(9052)["status"], self.vm(9051)["status"]), ("running", "stopped"))
        self.assertEqual(self.guests()["hello-dispatcher"]["active"], 9052)
        with open(os.path.join(sec, "hello-pool-active.pub"), encoding="utf-8") as f:
            self.assertEqual(f.read(), KEY + " hello-disp-9052\n")

    def test_a_stopped_active_slot_ha_started_again_is_handed_over_from(self):
        _sec, rc, out = self.second_slot(stopped=True, restarted=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.order, ["apply", "wait 9052", "check 9052", "retire 9051"], "as one that ran throughout")
        self.assertEqual((self.vm(9052)["status"], self.vm(9051)["status"]), ("running", "stopped"))

    def test_a_failed_handover_leaves_the_old_slot_alone_in_its_ha_rule(self):
        self.second_slot(rule=True, fail=["9052|test -s /etc/hello/pool-key.pub"])
        self.assertEqual(self.vm(9051)["status"], "running")
        self.assertEqual(self.rule_members(), "ct:9012,vm:9003,vm:9051", "the new slot left it as it was retired")

    def test_an_apply_that_never_got_the_lock_checks_once_and_fails_the_same_way(self):
        _sec, _rc, _out = self.second_slot(apply_rc=75, fail=["9052|test -s /etc/hello/pool-key.pub"])
        self.assertEqual(self.order, ["apply", "check 9052", "reapply", "retire 9052"], "one check, no wait")
        msg = [t for a, t in self.posts if a and "(handover)" in t][-1]
        self.assertIn("the after-readback hook's exit 75", msg)
        self.assertEqual(self.vm(9051)["status"], "running")

    # ---- a warm pool -------------------------------------------------------------------------------------------

    WORKERS = (9041, 9042, 9043)
    WHERE = types.MappingProxyType({9041: LOCAL, 9042: OTHER, 9043: OTHER})

    def pool(self):
        """hello-dispatcher as above, and its warm pool hello-pool enabled: the fixture's two workers (9041 on node1,
        9042 on node2) and a third, 9043 on node2, so a worker taken out leaves two."""
        self.dispatcher()
        self.enable("hello-pool")
        pool = self.tree["launch-templates"]["hello-pool"]
        pool["workers"].append({"vmid": 9043, "node": OTHER, "mac": "00:00:5E:00:53:43", "address": "192.0.2.43"})
        self.node(reads={"/etc/hello/pool-key.pub": WKEY + " pool-key@x\n",
                         "/etc/ssh/ssh_host_ed25519_key.pub": HOSTK + " root@w\n",
                         "/var/lib/hello/pool-state": '{"workers": {}}'},
                  addresses={str(r["vmid"]): [[r["address"]]] for r in pool["workers"]})
        self.patch("POOL_POLL", 0)
        return pool

    def new_key(self, **more):
        """The dispatcher's worker key changes (its slot swapped, say)."""
        self.node(reads=dict(self.node()["reads"], **{"/etc/hello/pool-key.pub": HOSTK + " pool-key@y\n"}), **more)

    def listed(self):
        return [w["vmid"] for w in json.loads(self.node()["files"]["/etc/hello/workers"])["workers"]]

    def refresh_now(self, *only):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW, only)
        return fails, out.getvalue()

    def made_since(self, n):
        return [x.split("--vmid ")[1].split()[0] for x in self.calls().splitlines()[n:]
                if x.startswith("pvesh create ") and "/qemu --vmid " in x]   # not the ssh around it

    def test_a_warm_pool_follows_its_dispatcher_and_each_worker_is_clean_keyed_and_listed(self):
        self.pool()
        self.tree["launch-templates"]["hello-pool"]["cpuUnits"] = 50
        rc, out = self.build()   # the build refreshes the dispatcher, then the pool after it
        self.assertEqual(rc, 0, out)
        st = self.node()
        for v in self.WORKERS:
            vm = self.vm(v)
            self.assertEqual((vm["status"], vm["tags"], vm["snapshots"], vm["node"]),
                             ("running", "pvebakery-guest;lt-hello-pool", ["clean"], self.WHERE[v]))
            self.assertEqual(vm["cfg"]["cpuunits"], 50)
            self.assertRegex(self.calls(), rf"--vmid {v} .*--onboot 0 ", "the dispatcher's reset starts it, not a boot")
            self.assertEqual(st["acl"][f"/vms/{v}"], ["hello-pool@pve", "PVEVMUser", "0"])
        self.assertEqual(st["files"]["/etc/hello/worker.conf"], "role = worker\n")
        self.assertEqual(st["files"]["/etc/ssh/authorized_keys.d/pool"],
                         f'restrict,from="192.0.2.51,192.0.2.52" {WKEY} hello-disp-9051\n')
        self.assertEqual(st["modes"]["/etc/ssh/authorized_keys.d/pool"], "644", "sshd reads it as the pool's user")
        listed = json.loads(st["files"]["/etc/hello/workers"])["workers"]
        self.assertEqual([(w["vmid"], w["address"], w["hostKey"]) for w in listed],
                         [(9041, "192.0.2.41", HOSTK), (9042, "192.0.2.42", HOSTK), (9043, "192.0.2.43", HOSTK)])
        c = self.calls().splitlines()

        def first(pat):
            return next(i for i, x in enumerate(c) if pat in x)
        self.assertLess(first("qemu/9051/status/start"), first(f"/nodes/{LOCAL}/qemu --vmid 9041"), "dispatcher first")
        self.assertLess(first("qemu/9041/status/shutdown"), first("qemu/9041/snapshot"), "a quiet disk")
        self.assertLessEqual(set(st.get("ha", {})), {"vm:9051"}, "no worker in HA")
        self.assertFalse([j for j in st.get("repl", []) if int(j["id"].split("-")[0]) in self.WORKERS], "no replicas")
        before = self.calls()
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertNotIn("--vmid 904", self.calls()[len(before):], "up to date: nothing made again")

    def test_a_pools_key_types_are_its_templates(self):
        """hostKeyType: each worker makes such a key before its snapshot, and that one is listed. A change of it makes
        the workers again one at a time; authorizedKey.type is the dispatcher's key's."""
        lt = self.pool()
        self.assertEqual(self.build()[0], 0)
        made = "ssh-keygen -q -t ecdsa -b 384 -N '' -f ssh_host_ecdsa_key"
        self.assertNotIn(made, json.dumps(self.node()["scripts"]), "the default: its first boot's key")
        self.assertNotIn("hostKeyType", json.dumps(self.guests()["hello-pool"]))
        lt["hostKeyType"] = "ecdsa-p384"
        self.node(reads=dict(self.node()["reads"], **{"/etc/ssh/ssh_host_ecdsa_key.pub": P384 + " root@w\n"}))
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.made_since(n), [str(v) for v in self.WORKERS])
        self.assertEqual(len([1 for _, sc in self.node()["scripts"] if made in sc and "sshd -T" in sc]), 3)
        listed = json.loads(self.node()["files"]["/etc/hello/workers"])["workers"]
        self.assertEqual({w["hostKey"] for w in listed}, {P384})
        n = len(self.calls().splitlines())
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.made_since(n), [], "up to date")
        lt["authorizedKey"]["type"] = "ecdsa-p384"
        self.assertEqual(self.refresh_now()[0], 1)
        self.assertIn("worker key isn't one ecdsa-p384 public key", self.posts[-1][1])
        self.node(reads=dict(self.node()["reads"], **{"/etc/hello/pool-key.pub": P384 + " pool-key@y\n"}))
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertIn(P384 + " hello-disp-9051", self.node()["files"]["/etc/ssh/authorized_keys.d/pool"])

    def test_a_worker_that_cant_make_its_host_key_is_removed(self):
        self.pool()["hostKeyType"] = "mldsa44-ed25519"
        self.node(fail=["test|ssh_host_mldsa44_ed25519_key"])
        self.assertEqual(self.build()[0], 1, "the build's test stage tries it first")
        self.assertIn("failed at test (hello-pool host key layout)", self.posts[-1][1])
        self.node(fail=["9041|ssh_host_mldsa44_ed25519_key"])
        rc, out = self.build()
        self.assertEqual(rc, 0, "the image is published")
        self.assertIn("no mldsa44-ed25519 host key (it needs OpenSSH 10.6 or later)", out)
        self.assertIsNone(self.vm(9041))

    def test_a_pool_with_guest_names(self):
        self.pool()
        self.tree["launch-templates"]["hello-dispatcher"]["guestName"] = "disp"
        self.tree["launch-templates"]["hello-pool"]["guestName"] = "worker"
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual([self.vm(v)["name"] for v in (9051, *self.WORKERS)],
                         ["disp-9051", "worker-9041", "worker-9042", "worker-9043"])
        self.assertEqual(self.vm(9041)["tags"], "pvebakery-guest;lt-hello-pool")
        self.assertEqual(self.node()["files"]["/etc/ssh/authorized_keys.d/pool"],
                         f'restrict,from="192.0.2.51,192.0.2.52" {WKEY} disp-9051\n')
        self.assertEqual(sorted(self.guests()), ["hello-dispatcher", "hello-pool"])

    def test_a_new_dispatcher_key_remakes_every_worker_and_puts_its_acl_back(self):
        self.pool()
        self.build()
        self.new_key()
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        c = self.calls().splitlines()[n:]
        for v in self.WORKERS:
            deleted = next(i for i, x in enumerate(c) if x.startswith(f"pvesh delete /nodes/{self.WHERE[v]}/qemu/{v} "))
            acl = next(i for i, x in enumerate(c) if f"set /access/acl --path /vms/{v} " in x)
            self.assertLess(deleted, acl, "the ACL Proxmox dropped with the VM is back")
            self.assertEqual(self.node()["acl"][f"/vms/{v}"][0], "hello-pool@pve")
        self.assertEqual(self.made_since(n), ["9041", "9042", "9043"], "one at a time")
        self.assertIn(HOSTK + " hello-disp-9051", self.node()["files"]["/etc/ssh/authorized_keys.d/pool"])

    def recorded_build(self, pipeline, n):
        """state.json's last good build of <pipeline>: above this node's newest manifest, another runner built it."""
        st = self.state()
        st[pipeline]["build"] = n
        pk.write_json(pk.STATE, st)

    def test_a_pool_follows_its_dispatchers_key_while_the_manifests_are_behind(self):
        self.pool()
        self.build()
        self.recorded_build("hello-files", 2)
        self.new_key()
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.made_since(n), ["9041", "9042", "9043"], "on the image the pool runs")
        self.assertEqual(self.guests()["hello-pool"]["image"], "img-hello-files-1.0.0-1.qcow2")
        self.assertEqual(self.listed(), list(self.WORKERS))

    def test_a_worker_out_of_date_by_image_only_waits_for_the_manifests(self):
        self.pool()
        self.build()
        self.recorded_build("hello-files", 2)
        rows = self.guests()
        rows["hello-pool"]["workers"]["9042"]["want"]["image"] = "img-hello-files-0.9.0-1.qcow2"
        pk.write_json(pk.GUESTS, rows)
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.made_since(n), [], "its image change waits")
        self.assertEqual(self.listed(), list(self.WORKERS), "and it goes on working")

    def test_a_pool_whose_images_manifest_is_missing_fails_before_any_worker_goes(self):
        self.pool()
        self.build()
        os.remove(os.path.join(pk.LIB, "images", "hello-files", "1.0.0-1.json"))
        self.new_key()
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertIn("guest hello-pool not refreshed (image check): img-hello-files-1.0.0-1.qcow2: no manifest",
                      self.posts[-1][1])
        self.assertNotIn("pvesh delete", "\n".join(self.calls().splitlines()[n:]))
        self.assertEqual([self.vm(v)["status"] for v in self.WORKERS], ["running"] * 3)

    def test_a_worker_the_dispatcher_still_holds_is_left_alone(self):
        self.pool()
        self.build()
        self.patch("POOL_RELEASE_TIMEOUT", 0)
        self.new_key()
        self.node(reads=dict(self.node()["reads"], **{"/var/lib/hello/pool-state": '{"workers": {"9041": "busy"}}'}))
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1)
        self.assertIn("worker 9041 not let go by hello-disp-9051 after 0 s (still held)", self.posts[-1][1])
        self.assertNotIn("delete /nodes/node1/qemu/9041", "\n".join(self.calls().splitlines()[n:]))
        self.assertEqual(self.vm(9041)["status"], "running")
        self.assertEqual(self.listed(), [], "but no longer listed: its key is the old dispatcher key's")

    def test_a_state_file_that_isnt_fresh_or_is_missing_counts_as_held(self):
        self.pool()
        self.build()
        self.patch("POOL_RELEASE_TIMEOUT", 0)
        for extra, why in (({"mtimes": {"/var/lib/hello/pool-state": 1000.0}}, "older than the new pool file"),
                           ({"missing": ["/var/lib/hello/pool-state"]}, "no state file: a dispatcher without one")):
            st = self.node()
            st["reads"]["/etc/hello/pool-key.pub"] = HOSTK
            st.update(extra)
            self.node(st)
            n = len(self.calls().splitlines())
            fails, out = self.refresh_now()
            self.assertEqual(fails, 1, why)
            self.assertIn("worker 9041 not let go", self.posts[-1][1], why)
            self.assertNotIn("delete /nodes/node1/qemu/9041", "\n".join(self.calls().splitlines()[n:]), why)
            for k in extra:
                st.pop(k)
            self.node(st)

    def test_the_clean_snapshots_shutdown_is_never_forced(self):
        self.pool()
        self.build()
        self.assertIn("qemu/9041/status/shutdown --timeout 300 --forceStop 0", self.calls(), "never forced for clean")

    def test_a_worker_that_lost_its_clean_snapshot_is_made_again(self):
        self.pool()
        self.build()
        st = self.node()
        st["vms"]["9042"]["snapshots"] = []
        self.node(st)
        n = len(self.calls().splitlines())
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.made_since(n), ["9042"])

    def test_a_refused_image_leaves_every_worker_in_the_pool(self):
        """The image is checked on each stale worker's node before any is let go: refused, none is taken out of the
        pool, released or destroyed."""
        self.pool()
        self.build()
        writes = []
        self.patch("write_pool", lambda d, lt, rows, have, log: writes.append([r["vmid"] for r in rows]))
        self.patch("check_image", lambda node, image: (_ for _ in ()).throw(
            pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")))
        st = self.guests()
        for w in st["hello-pool"]["workers"].values():   # stale by image
            w["want"]["image"] = "img-hello-files-0.9.0-1.qcow2"
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(st, f)
        before = self.calls()
        fails, out = self.refresh_now("hello-pool")
        self.assertEqual(fails, 1, out)
        self.assertTrue(all(w == list(self.WORKERS) for w in writes), f"no worker taken out of the list: {writes}")
        self.assertNotIn("--vmid 904", self.calls()[len(before):], "no worker made again")
        for v in self.WORKERS:
            self.assertEqual(self.vm(v)["status"], "running")

    def test_a_new_image_takes_the_workers_out_one_at_a_time_the_others_keep_working(self):
        self.pool()
        self.build()
        writes = []
        real = pk.write_pool

        def spy(d, lt, rows, have, log):
            writes.append([r["vmid"] for r in rows])
            return real(d, lt, rows, have, log)
        self.patch("write_pool", spy)
        st = self.guests()
        for w in st["hello-pool"]["workers"].values():   # stale by image only: same dispatcher slot and key
            w["want"]["image"] = "img-hello-files-0.9.0-1.qcow2"
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(st, f)
        fails, out = self.refresh_now("hello-pool")
        self.assertEqual(fails, 0, out)
        self.assertEqual(writes[0], list(self.WORKERS), "all still listed at the start")
        for v in self.WORKERS:
            out_of_pool = [w for w in writes if v not in w]
            self.assertTrue(out_of_pool and all(len(w) == 2 for w in out_of_pool),
                            f"{v} out on its own, the other two listed")
        self.assertEqual(writes[-1], list(self.WORKERS))

    def test_a_new_dispatcher_key_takes_every_worker_out_at_once(self):
        self.pool()
        self.build()
        writes = []
        real = pk.write_pool
        self.patch("write_pool", lambda d, lt, rows, have, log: writes.append([r["vmid"] for r in rows])
                   or real(d, lt, rows, have, log))
        self.new_key()
        self.assertEqual(self.refresh_now("hello-pool")[0], 0)
        self.assertEqual(writes[0], [], "the old key's workers can't serve the new key: none listed")

    def test_a_row_moved_to_another_node_is_made_again_there_alone(self):
        pool = self.pool()
        self.build()
        image = self.guests()["hello-pool"]["image"]
        os.makedirs(self.remote("node3"))
        shutil.copy(os.path.join(self.d, "import_dir", image), self.remote("node3"))
        pool["workers"][1]["node"] = "node3"   # 9042
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        c = self.calls().splitlines()[n:]
        self.assertTrue(any(x.startswith(f"pvesh delete /nodes/{OTHER}/qemu/9042 ") for x in c),
                        "destroyed where it was")
        self.assertEqual(self.made_since(n), ["9042"], "only the moved row")
        self.assertTrue(any("create /nodes/node3/qemu --vmid 9042 " in x for x in c))
        self.assertEqual((self.vm(9042)["node"], self.vm(9042)["snapshots"]), ("node3", ["clean"]))
        self.assertEqual(self.node()["acl"]["/vms/9042"][0], "hello-pool@pve")
        self.assertEqual(self.guests()["hello-pool"]["workers"]["9042"]["node"], "node3")
        n = len(self.calls().splitlines())
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.made_since(n), [], "settled: nothing made again")

    def test_a_worker_on_an_offline_node_waits_and_the_others_are_made_for_a_new_key(self):
        self.pool()
        self.build()
        st = self.node()
        st["vms"]["9043"]["node_down"] = True   # its node offline: /cluster/resources says "unknown"
        st["reads"]["/etc/hello/pool-key.pub"] = HOSTK   # the dispatcher swapped slots
        self.node(st)
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.made_since(n), ["9041", "9042"], "the pool goes on with two workers")
        self.assertIn("workers 9043 left as they are until their node is back", out)
        self.assertNotIn("/qemu/9043", "\n".join(self.calls().splitlines()[n:]), "nothing asked of a node that's down")
        self.assertEqual(self.listed(), [9041, 9042], "the old key's worker isn't listed")
        st = self.node()
        st["vms"]["9043"]["node_down"] = False   # back
        self.node(st)
        n = len(self.calls().splitlines())
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.made_since(n), ["9043"])

    def test_a_row_moved_to_an_offline_node_waits_where_it_is(self):
        pool = self.pool()
        self.build()
        pool["workers"][1]["node"] = "node3"   # 9042
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "offline"})
        n = len(self.calls().splitlines())
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.made_since(n), [])
        self.assertEqual((self.vm(9042)["node"], self.vm(9042)["status"]), (OTHER, "running"), "still working")
        self.assertIn(9042, self.listed())

    def test_a_dispatcher_that_refuses_the_agent_for_a_moment_still_gets_its_workers(self):
        # A new slot's first replication freezes its filesystems just as the pool reads its key
        self.pool()
        self.build()
        self.new_key(refuse={"9051": {"guest-exec": 1, "guest-exec-status": 1}, "9042": {"guest-exec": 1}})
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.node()["refused"], ["9051 guest-exec", "9051 guest-exec-status", "9042 guest-exec"])
        self.assertIn(HOSTK + " hello-disp-9051", self.node()["files"]["/etc/ssh/authorized_keys.d/pool"])
        self.assertEqual(self.listed(), list(self.WORKERS))

    def test_a_dispatcher_whose_agent_keeps_refusing_fails_the_pool_naming_it_and_touches_no_worker(self):
        self.pool()
        self.build()
        before = {v: self.vm(v) for v in self.WORKERS}
        self.patch("AGENT_FROZEN_WAIT", 0)
        self.new_key(refuse={"9051": {"guest-exec-status": -1}})
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1)
        self.assertIn(f"guest hello-pool not refreshed: AgentError: VM 9051 (hello-disp-9051) on {OTHER}, dispatcher "
                      "key: agent exec-status (still refused after 0 s): Agent error: Command guest-exec-status has "
                      "been disabled", self.posts[-1][1])
        self.assertEqual({v: self.vm(v) for v in self.WORKERS}, before, "no worker taken out or made again")

    def test_a_worker_whose_agent_keeps_refusing_is_removed_and_named(self):
        self.pool()
        self.patch("AGENT_FROZEN_WAIT", 0)
        self.node(refuse={"9041": {"guest-exec": -1}})
        _rc, out = self.build()
        self.assertIn(f"VM 9041 on {LOCAL}: worker.conf not written (CalledProcessError, start still refused after "
                      "0 s, nothing ran)", out)
        self.assertIsNone(self.vm(9041), "the half-made worker is removed")
        self.assertIsNone(self.vm(9042), "the rest wait")

    def test_a_pool_the_cluster_cant_place_is_quiet_while_up_to_date_and_fails_when_due(self):
        # As for an up-to-date guest: no alert for a pool with nothing to do
        self.pool()
        self.assertEqual(self.build()[0], 0)
        real = pk.pvesh_json

        def pvesh_json(*a, **kw):
            if a[:2] == ("get", "/cluster/resources"):
                raise subprocess.TimeoutExpired("pvesh", 60)
            return real(*a, **kw)
        posts = len(self.posts)
        with mock.patch.object(pk, "pvesh_json", pvesh_json):
            fails, out = self.refresh_now("hello-pool")
        self.assertEqual(fails, 0, out)
        self.assertIn("hello-pool: up to date; where hello-dispatcher runs not read (TimeoutExpired), so the pool not "
                      "checked", out)
        self.assertEqual(self.posts[posts:], [])
        st = self.guests()
        good = st["hello-pool"]["workers"]["9042"]["want"]["image"]
        st["hello-pool"]["workers"]["9042"]["want"]["image"] = "img-hello-files-1.0.0-0.qcow2"   # one worker due
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(st, f)
        with mock.patch.object(pk, "pvesh_json", pvesh_json):
            fails, out = self.refresh_now("hello-pool")
        self.assertEqual(fails, 1, out)
        self.assertTrue(any(a and "guest hello-pool not refreshed: TimeoutExpired" in t for a, t in self.posts[posts:]))
        # Due for another reason than an image: a row's node, a removed row, the dispatcher's slot
        st["hello-pool"]["workers"]["9042"]["want"]["image"] = good   # up to date again
        fresh = copy.deepcopy(st)
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
        with mock.patch.object(pk, "pvesh_json", pvesh_json):
            fails, out = self.refresh_now("hello-pool")
        self.assertEqual(fails, 0, out)
        self.assertIn("so the pool not checked", out, "the state each case starts from is quiet")
        for due in ("node", "row", "slot"):   # one reason at a time, each from the up-to-date state
            st = copy.deepcopy(fresh)
            if due == "node":
                st["hello-pool"]["workers"]["9042"]["node"] = "node3"
            elif due == "row":
                st["hello-pool"]["workers"]["9049"] = st["hello-pool"]["workers"]["9042"]
            else:
                st["hello-pool"]["workers"]["9042"]["want"]["dispatcher"] = 9052
            with open(pk.GUESTS, "w", encoding="utf-8") as f:
                json.dump(st, f)
            with mock.patch.object(pk, "pvesh_json", pvesh_json):
                fails, out = self.refresh_now("hello-pool")
            self.assertEqual(fails, 1, (due, out))
            self.assertNotIn("so the pool not checked", out, due)

    def test_a_pool_without_a_running_dispatcher_waits(self):
        self.pool()
        self.tree["launch-templates"]["hello-dispatcher"]["enabled"] = False   # the build refreshes the pool only
        _rc, out = self.build()
        self.assertIn("no running hello-dispatcher slot yet", out)
        self.assertTrue(any("guest hello-pool not refreshed" in t for _, t in self.posts))
        self.assertFalse([v for v in self.node()["vms"] if int(v) in self.WORKERS])

    def test_a_row_taken_out_is_let_go_then_destroyed(self):
        pool = self.pool()
        self.build()
        pool["workers"] = pool["workers"][:2]
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertIsNone(self.vm(9043))
        self.assertEqual(self.listed(), [9041, 9042])
        self.assertEqual(sorted(self.guests()["hello-pool"]["workers"]), ["9041", "9042"])

    def test_a_worker_that_fails_its_launch_is_removed_and_stops_the_rest(self):
        self.pool()
        self.node(fail=["9041|/usr/local/bin/hello-check"])   # the worker's check, not the test instance's
        self.patch("HEALTH_TRIES", 1)
        self.build()
        self.assertIsNone(self.vm(9041))
        self.assertIsNone(self.vm(9042), "the recreation stops at the first failure")
        self.assertEqual(self.listed(), [])

    def test_a_worker_not_on_its_rows_address_is_removed_and_its_reservation_named(self):
        """No DHCP reservation for the row's MAC: the worker comes up elsewhere and the dispatcher could never reach
        it, so it's refused before its files go in, and never listed."""
        self.pool()
        self.patch("ADDRESS_WAIT", 0)
        right = self.node()["addresses"]
        for has, said in (([["192.0.2.141"]], "it has 192.0.2.141."), ([[]], "it has no IPv4 address."),
                          ([None], "its addresses couldn't be read.")):
            self.node(addresses=dict(right, **{"9041": has}))
            _rc, out = self.build()
            self.assertIn(f"not on its row's address 192.0.2.41 after 0 s: {said} Check the DHCP reservation of "
                          "00:00:5E:00:53:41 to 192.0.2.41", out)
            self.assertIn("00:00:5E:00:53:41", self.posts[-1][1], "the alert names it too")
            self.assertNotIn("still runs", self.posts[-1][1], "no worker ran before, or it's gone by now")
            self.assertIsNone(self.vm(9041), "the half-made worker is removed")
            self.assertIsNone(self.vm(9042), "the rest wait")
            self.assertNotIn("/etc/hello/worker.conf", self.node()["files"], "refused before its files")
            self.assertEqual(self.listed(), [])
        self.node(addresses=right)   # the reservation made: the next refresh makes the workers
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.listed(), list(self.WORKERS))

    def test_a_worker_whose_lease_comes_after_its_agent_is_waited_for(self):
        self.pool()
        self.node(addresses=dict(self.node()["addresses"], **{"9041": [None, [], ["192.0.2.141"], ["192.0.2.41"]]}))
        rc, out = self.build()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.listed(), list(self.WORKERS))

    # ---- secrets, guests that aren't ours, failed imports, stops ------------------------------------------------

    def test_secrets_reach_the_guest_on_stdin_never_as_an_argument(self):
        sec = os.path.join(self.d, "secrets")
        os.makedirs(sec)
        with open(os.path.join(sec, "test-token"), "w", encoding="utf-8") as f:
            f.write("s3cr3t-value")
        self.patch("SECRETS_DIR", sec)
        self.enable("hello")
        self.tree["launch-templates"]["hello"]["secrets"] = ["test-token"]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], "s3cr3t-value")
        self.assertNotIn("s3cr3t-value", self.calls(), "never on a command line")
        self.assertNotIn("s3cr3t-value", "".join(t for _, t in self.posts))

    def secret(self, lt, content="s3cr3t-value"):
        """<lt> given the secret test-token, in a secrets directory of its own; returns the file."""
        sec = os.path.join(self.d, "secrets")
        os.makedirs(sec, exist_ok=True)
        path = os.path.join(sec, "test-token")
        with open(path, "wb") as f:
            f.write(content.encode("utf-8") if isinstance(content, str) else content)
        self.patch("SECRETS_DIR", sec)
        self.tree["launch-templates"][lt]["secrets"] = ["test-token"]
        return path

    def assert_secret_failure(self, lt, why):
        """<lt>'s refresh failed reading test-token (<why>, the exception's type only), and isn't held."""
        alerts = [t for a, t in self.posts if a and f"guest {lt} not refreshed (secrets)" in t]
        self.assertEqual(len(alerts), 1, self.posts)
        self.assertIn(f"{lt}: secret test-token: ", alerts[0])
        self.assertIn(f"not read ({why}); nothing changed", alerts[0])
        self.assertNotIn(lt, self.holds(), "never held: putting the file back is enough for the next run")

    def test_a_missing_secret_fails_a_two_slots_refresh_before_the_idle_slot_is_destroyed(self):
        self.enable("hello")
        path = self.secret("hello")
        self.run_it()
        self.run_it()   # 9001 made, then 9002: 9001 is now the stopped rollback, the slot the next refresh replaces
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        os.remove(path)
        before = len(self.calls())
        self.run_it()
        self.assert_secret_failure("hello", "FileNotFoundError")
        self.assertIsNotNone(self.vm(9001), "the rollback slot kept")
        self.assertEqual(self.vm(9002)["status"], "running")
        self.assertEqual((self.guests()["hello"]["active"], self.guests()["hello"]["image"]), (9002, IMG2))
        self.assertNotIn(f"delete /nodes/{OTHER}/qemu/9001", self.calls()[before:], "the rollback slot not destroyed")
        self.assertNotIn("qemu/9002/status/shutdown", self.calls()[before:])

    def test_a_missing_secret_fails_a_same_identity_swap_before_its_marker_and_stop(self):
        self.enable("hello-same")
        path = self.secret("hello-same")
        self.run_it()
        disk = self.disk_of()
        os.remove(path)
        writes = []
        real = pk.write_json
        with mock.patch.object(pk.module("common"), "write_json",
                               side_effect=lambda p, st: (writes.append(json.dumps(st)), real(p, st))[1]):
            before = len(self.calls())
            self.run_it()
        self.assert_secret_failure("hello-same", "FileNotFoundError")
        self.assertEqual((self.disk_of(), self.vm(SAME)["status"]), (disk, "running"), "never stopped")
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", self.calls()[before:])
        self.assertFalse(any('"swap"' in w for w in writes), "no swap marker written")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)
        # Back, as a {from, as} entry: the next run swaps, with no hold to clear first
        os.makedirs(os.path.join(os.path.dirname(path), "deploy"))
        with open(os.path.join(os.path.dirname(path), "deploy", "token"), "w", encoding="utf-8") as f:
            f.write("s3cr3t-deploy")
        self.tree["launch-templates"]["hello-same"]["secrets"] = [{"from": "deploy/token", "as": "test-token"}]
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.guests()["hello-same"]["image"], IMG3)
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], "s3cr3t-deploy")

    def test_a_missing_secret_fails_a_first_launch_before_anything_is_made(self):
        self.enable("hello-same")
        os.remove(self.secret("hello-same"))
        self.run_it()
        self.assert_secret_failure("hello-same", "FileNotFoundError")
        self.assertIsNone(self.vm(SAME))

    def test_a_secret_that_isnt_utf8_fails_naming_only_the_exception_type(self):
        self.enable("hello-same")
        self.secret("hello-same", b"\xffs3cr3t-value")
        self.run_it()
        self.assert_secret_failure("hello-same", "UnicodeDecodeError")
        self.assertIsNone(self.vm(SAME))
        # The posts name the secret's path, under a random temp directory ([a-z0-9_]): check only for what that
        # can't hold (a hyphen, a backslash, spaces), or a directory named like /tmp/stubpve-xxffin_x/ fails it
        posts = "".join(t for _, t in self.posts)
        self.assertNotIn("s3cr3t-value", posts)
        for leak in ("\\xff", "can't decode", "invalid start byte"):   # the bytes' repr, the decoder's message
            self.assertNotIn(leak, posts, "not the bytes the decode met")

    def test_a_slot_vmid_that_isnt_ours_ends_the_refresh_before_anything(self):
        self.enable("hello")
        self.node(others=[{"type": "qemu", "vmid": 9002, "node": OTHER, "tags": "prod", "name": "someone"}])
        self.run_it()
        self.assertIsNone(self.vm(9001), "no slot made either")
        self.assertIn("isn't tagged pvebakery-guest;lt-hello", self.posts[-1][1])
        self.assertNotIn("qemu/9002/status/shutdown", self.calls())

    def test_a_failed_disk_import_puts_the_old_disk_back_and_starts_it(self):
        self.enable("hello-same")
        self.run_it()
        first = self.disk_of()
        self.node(import_fail=True)
        self.run_it()
        self.assertEqual(self.disk_of(), first)
        self.assertEqual(self.vm(SAME)["status"], "running", "up again, not left shut down")

    def test_a_failed_first_import_leaves_nothing(self):
        self.enable("hello-same")
        self.node(import_fail_create=True)
        self.run_it()
        self.assertIsNone(self.vm(SAME))

    def test_a_failed_swap_puts_the_stop_handler_back(self):
        self.enable("hello-same")
        self.run_it()
        self.node(import_fail=True)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
            self.run_it()   # build 2: the swap fails, the old disk goes back
            self.assertIs(signal.getsignal(signal.SIGTERM), pk.stopped, "stoppable again for the next guest")
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_the_data_volume_script_ends_at_the_first_failure(self):
        self.enable("hello-same")
        self.run_it()
        mount = next(sc for n, sc in self.node()["scripts"] if "mkfs.ext4" in sc)
        self.assertIn("set -eu\ndev=", mount)

    def test_a_stop_during_refreshes_ends_the_run(self):
        self.enable("hello", "hello-same")
        self.run_it()
        self.run_it()   # image 2 everywhere: hello on 9002, hello-same swapped
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
        self.node(sigterm_on="systemctl is-active -q hello.service")   # hello's health check: systemd stops the run
        before = len(self.node()["scripts"])
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with redirect_stdout(io.StringIO()), self.assertRaises(pk.BuildFailed):
                pk.refresh_all(self.tree, NOW)
        finally:
            signal.signal(signal.SIGTERM, previous)
        later = [n for n, _ in self.node()["scripts"][before:]]
        self.assertTrue(later and all(n.startswith("hello-90") for n in later), later)
        self.assertFalse([n for n in later if n.startswith("hello-same")], "hello-same, next in line, not touched")
        self.assertIn("guest refresh stopped at hello", self.posts[-1][1])

    # A stop during the cleanup after an ordinary failure (https://github.com/sethkor/pvebakery/issues/229): the
    # cleanup is finished, then the run ends; it used to be logged as the cleanup's failure and the run went on

    def assert_stopped_at(self, name, says):
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn(f"guest refresh stopped at {name}: systemd stopped the run", text)
        self.assertIn(says, text, "the first failure is named too")

    def test_a_stop_as_a_failed_new_slot_is_destroyed_ends_the_run_once_its_gone(self):
        self.enable("hello")
        self.run_it()
        self.run_it()   # 9002 runs image 2
        self.tree["launch-templates"]["hello"]["pin"] = IMG1   # the next refresh makes 9001 again
        st = self.node()
        del st["vms"]["9001"]   # no rollback slot, so the only destroy is the failed new slot's
        self.node(st)
        self.node(fail=["9001|systemctl is-active -q hello.service"])
        self.stopped_at(f"delete /nodes/{OTHER}/qemu/9001 ")
        self.assertIsNone(self.vm(9001), "destroyed despite the stop")
        self.assertEqual(self.vm(9002)["status"], "running")
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assert_stopped_at("hello", "And hello-9001: ")

    def test_a_stop_as_a_failed_first_creation_is_destroyed_ends_the_run_once_its_gone(self):
        self.run_it()   # the image, with no guest enabled
        self.enable("hello-same")
        self.node(fail=[f"{SAME}|mountpoint -q /srv/data"])
        self.stopped_at(f"delete /nodes/{OTHER}/qemu/{SAME} ")
        self.assertIsNone(self.vm(SAME), "destroyed despite the stop")
        self.assertNotIn("hello-same", pk.load_json(pk.guests_path()), "never recorded")
        self.assert_stopped_at("hello-same", f"Nothing ran before it: the half-made VM {SAME} is removed")

    def test_a_stop_as_a_failed_worker_is_destroyed_ends_the_run_once_its_gone(self):
        self.pool()
        self.tree["launch-templates"]["hello-pool"]["enabled"] = False
        self.build()   # the dispatcher alone
        self.enable("hello-pool")
        self.patch("AGENT_FROZEN_WAIT", 0)
        self.node(refuse={"9041": {"guest-exec": -1}})
        self.stopped_at(f"delete /nodes/{LOCAL}/qemu/9041 ")
        self.assertIsNone(self.vm(9041), "destroyed despite the stop")
        self.assertIsNone(self.vm(9042), "the next worker isn't made")
        self.assert_stopped_at("hello-pool", "worker.conf not written")

    def test_a_build_with_no_guests_of_its_recipe_refreshes_none(self):
        self.enable("hello")
        self.tree["launch-templates"]["hello"]["recipe"] = "other"   # hello's guest now belongs to another recipe
        self.run_it()
        self.assertIsNone(self.vm(9001), "a hello build doesn't refresh guests of other recipes")

    def test_a_pinned_image_is_never_pruned(self):
        self.enable("hello")
        self.run_it()
        self.tree["launch-templates"]["hello"]["pin"] = IMG1   # held on build 1
        # The lifecycle keeps the smallest `keep` of the tree's distributions (keep-two's: 2)
        keep = min(d["lifecycle"]["keep"] for d in self.tree["distribution"].values())
        for _ in range(keep + 1):
            self.run_it()   # builds 2 to keep + 2: keep alone would prune build 1
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, IMG1)))
        self.assertEqual(sorted(f for f in os.listdir(pk.IMPORT_DIR) if f.startswith("img-hello-")),
                         [f"img-hello-1.0.0-{n}.qcow2" for n in (1, *range(3, keep + 3))],
                         "the newest `keep`, plus the pin")

    # ---- refresh windows ---------------------------------------------------------------------------------------

    def clock_at(self, at):
        """datetime.datetime.now() is <at> for the rest of the test (the refresh after a build reads the clock)."""
        real = datetime.datetime

        class Clock(real):
            @classmethod
            def now(cls, tz=None):
                return at
        p = mock.patch.object(pk.datetime, "datetime", Clock)
        p.start()
        self.addCleanup(p.stop)

    def test_after_a_build_the_window_is_checked_at_the_time_of_the_refresh(self):
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["refreshWindow"] = "03:00-04:00"
        started_at = datetime.datetime(2026, 10, 17, 3, 15)   # the build starts in the window...
        self.clock_at(datetime.datetime(2026, 10, 17, 4, 40))   # ...and finishes after it closed
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            pk.run_pipeline(self.tree, "hello", started_at, "abc")
        self.assertIsNone(self.vm(SAME), "not swapped at 04:40, outside 03:00-04:00")

    def test_a_window_that_starts_where_it_ends_is_refused(self):
        tmp = os.path.join(self.d, "tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(tmp, d))
        case = bakery.TreeCase()
        case.root = tmp
        case.edit(os.path.join("launch-templates", "hello-same.yml"),
                  lambda doc: doc.update(refreshWindow="03:00-03:00"))
        with self.assertRaises(pk.Invalid) as cm:
            pk.check_all(tmp)
        self.assertIn("start and end different", str(cm.exception))

    def test_a_guest_waits_for_its_window_unless_asked_by_name(self):
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["refreshWindow"] = "03:00-04:00"
        self.clock_at(NOW)
        self.run_it()   # NOW is 12:00
        self.assertIsNone(self.vm(SAME), "outside its window")
        out = io.StringIO()
        with redirect_stdout(out):
            pk.refresh_all(self.tree, NOW, ["hello-same"], force=True)
        self.assertEqual(self.vm(SAME)["status"], "running", "asked for by name: now")

    def built_at_noon(self):
        """hello built at NOW (12:00), so its refresh leaves a 03:00-04:00 guest unmade."""
        self.clock_at(NOW)
        self.run_it()
        self.assertIsNone(self.vm(SAME))

    def test_a_window_that_opens_during_the_run_gets_its_guest_at_the_end(self):
        # A run that reached the guest before its window opened comes back to it once the window has opened
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["refreshWindow"] = "03:00-04:00"
        self.built_at_noon()
        times = iter([datetime.datetime(2026, 10, 17, 2, 50)])   # reached before 03:00, then the clock moves on

        def clock():
            return next(times, datetime.datetime(2026, 10, 17, 3, 5))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW, clock=clock), 0, out.getvalue())
        self.assertEqual(self.vm(SAME)["status"], "running", out.getvalue())
        self.assertIn("refresh hello-same: its window 03:00-04:00 opened during this run", out.getvalue())

    def test_a_window_still_shut_at_the_end_of_the_run_waits(self):
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["refreshWindow"] = "03:00-04:00"
        self.built_at_noon()
        out = io.StringIO()
        with redirect_stdout(out):
            pk.refresh_all(self.tree, NOW, clock=lambda: datetime.datetime(2026, 10, 17, 2, 50))
        self.assertIsNone(self.vm(SAME))
        self.assertEqual(out.getvalue().count("refresh hello-same: outside its window 03:00-04:00; at the next one"), 1)

    # ---- the run lock and systemd's stop ------------------------------------------------------------------------

    def hold_lock(self, what="refresh"):
        """run.lock held as v0.14.0's job on this node holds it, run.json as that release marks it."""
        os.makedirs(pk.LIB, exist_ok=True)
        lock = open(os.path.join(pk.LIB, "run.lock"), "w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = datetime.datetime(2026, 10, 16, 9, 5).timestamp()
        pk.write_json(os.path.join(pk.CLUSTER_LIB, "run.json"),
                      {"node": LOCAL, "pid": 1, "what": what, "started": started})

    def test_refresh_waits_for_a_build_instead_of_giving_way(self):
        os.makedirs(pk.LIB, exist_ok=True)
        with open(os.path.join(pk.LIB, "run.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            err = io.StringIO()
            with mock.patch.object(pk, "LOCK_WAIT", 0), mock.patch.object(sys, "stderr", err), \
                    redirect_stdout(io.StringIO()):
                rc = pk.main(["refresh"])
        self.assertEqual(rc, 1)
        self.assertIn("still locked after 0 s, by an unmarked job; ", err.getvalue())
        self.assertEqual([a for a, t in self.posts if "refresh not started" in t], [False], "posted once, no alert")

    def test_a_stop_while_the_refresh_waits_is_not_started(self):
        self.hold_lock("build hello")
        err = io.StringIO()
        with mock.patch.object(pk.time, "sleep", lambda s: signal.raise_signal(signal.SIGTERM)), \
                mock.patch.object(sys, "stderr", err), redirect_stdout(io.StringIO()):
            rc = pk.main(["refresh"])
        self.assertEqual(rc, 1)
        self.assertIn("systemd stopped it while it waited for its lock (held by build hello", err.getvalue())
        self.assertTrue(any("refresh not started" in t for a, t in self.posts))

    def test_a_stop_outside_a_guests_refresh_is_said_once(self):
        self.patch("refresh_all", lambda *a, **kw: pk.stopped(signal.SIGTERM, None))
        with mock.patch.object(sys, "stderr", io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(pk.main(["refresh"]), 1)
        self.assertEqual([a for a, t in self.posts if "stopped by systemd outside a guest's refresh" in t], [True])
        self.assertFalse(os.path.exists(os.path.join(pk.CLUSTER_LIB, "run.json")), "its mark cleared")

    def test_templates_checked(self):
        t = pk.check_all(bakery.TREE)
        self.assertIn("hello-same", t["launch-templates"])
        tmp = os.path.join(self.d, "tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(tmp, d))
        case = bakery.TreeCase()
        case.root = tmp

        def bad(name, change, msg):
            rel = os.path.join("launch-templates", f"{name}.yml")
            with open(os.path.join(tmp, rel), encoding="utf-8") as f:
                orig = f.read()
            case.edit(rel, change)
            with self.assertRaises(pk.Invalid) as cm:
                pk.check_all(tmp)
            self.assertIn(msg, str(cm.exception))
            with open(os.path.join(tmp, rel), "w", encoding="utf-8") as f:
                f.write(orig)
        # two slots take a data volume only with a baked check (the new slot's, before the volume moves over)
        bad("hello", lambda d: d.update(dataVolume={"sizeGiB": 1, "mountPoint": "/srv"},
                                        healthCheck={"command": "true"}), "needs healthCheck.baked")
        bad("hello-dispatcher", lambda d: d.update(dataVolume={"sizeGiB": 1, "mountPoint": "/srv"}),
            "dataVolume: not with readBack")
        for mp in ("srv", "/", "/srv,backup=1", "/srv/../etc", "/srv/.", "/srv/", "/srv data", "/srv'x"):
            bad("hello-same", lambda d, m=mp: d.update(dataVolume={"sizeGiB": 1, "mountPoint": m}),
                "mountPoint an absolute path")
        bad("hello", lambda d: d.update(pin="img-other-1.0.0-1.qcow2"), "pin: an image file of recipe hello")
        bad("hello", lambda d: d["network"].update(gateway="not-an-ip"), "gateway: a.b.c.d")

    # ---- template VMs: runner-ephemeral, on hello's images ------------------------------------------------------

    def templates(self, rows=({"node": OTHER, "vmids": [9023, 9024]},)):
        self.tree["launch-templates"]["runner-ephemeral"] = dict(
            self.tree["launch-templates"]["runner-ephemeral"], recipe="hello", enabled=True, templates=list(rows))

    def on(self, node=OTHER):
        return self.guests()["runner-ephemeral"]["nodes"][node]

    def refresh_again(self):
        with redirect_stdout(io.StringIO()):
            return pk.refresh_all(self.tree, NOW)

    def test_a_build_makes_a_template_vm_never_started(self):
        self.templates()
        self.tree["launch-templates"]["runner-ephemeral"]["cpuUnits"] = 50
        self.assertEqual(self.run_it()[0], 0)
        t = self.vm(9023)
        self.assertEqual(t["cfg"].get("template"), 1)
        self.assertEqual(t["cfg"]["cpuunits"], 50, "its linked clones start with it")
        self.assertEqual(t["status"], "stopped")
        self.assertEqual(t["image"], IMG1)
        self.assertEqual(t["tags"], "pvebakery-template;runner-ephemeral", "never pvebakery-guest: an audit skips it")
        self.assertEqual(t["name"], "runner-template-9023")
        self.assertEqual(t["cfg"]["description"], "pvebakery-image: img-hello-1.0.0-1")
        self.assertEqual(t["net0"], "virtio,bridge=vmbr0", "no MAC: each clone gets its own")
        self.assertIn("size=32G", t["cfg"]["scsi0"], "the template's 32 GiB, not the recipe's 4")
        self.assertIsNone(self.vm(9024))
        c = self.calls()
        self.assertIn("--onboot 0", c)
        self.assertNotIn("qemu/9023/status/start", c)
        self.assertNotIn("qemu/9023/agent", c)
        self.assertFalse(self.node().get("ha"))
        self.assertFalse(self.node().get("repl"))
        self.assertEqual(self.on()["active"], 9023)
        self.assertIn(f"runner-ephemeral: template VM 9023 on {OTHER} made from {IMG1}", self.posts[-1][1])
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.calls().count("/template"), 1, "up to date: nothing made again")

    def test_a_refused_image_keeps_the_older_template_and_isnt_held(self):
        """The template strategy checks each node's copy before the older template goes; a refusal there alerts and
        is retried (only two-slots and same-identity hold)."""
        self.templates()
        self.run_it()   # 9023 from image 1
        self.patch("check_image", lambda node, image: (_ for _ in ()).throw(
            pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")))
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        self.assertEqual(self.vm(9023)["image"], IMG1, "the current template stays")
        self.assertIsNone(self.vm(9024), "no new one made")
        self.assertTrue(any(a and "runner-ephemeral not refreshed" in t and "planted" in t for a, t in self.posts))
        alert = next(t for a, t in self.posts if a and "runner-ephemeral not refreshed" in t)
        self.assertIn("planted. The current template stays.", alert, "one ending, not two")
        self.assertNotIn("Nothing was changed", alert, "the node's own ending is dropped for the alert's")
        self.assertNotIn("runner-ephemeral", self.holds(), "a template retries")

    def test_the_next_build_uses_the_other_vmid_and_the_older_one_goes(self):
        self.templates()
        self.run_it()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.vm(9024)["image"], IMG2)
        self.assertIsNone(self.vm(9023), "no clone uses it: destroyed")
        self.assertEqual(self.on()["active"], 9024)
        self.assertIsNone(self.on()["previous"])
        self.assertIn(f"VM 9023 ({IMG1}) destroyed", self.posts[-1][1])
        self.run_it()
        self.assertEqual(self.vm(9023)["image"], IMG3, "and back again")
        self.assertIsNone(self.vm(9024))

    def test_an_older_template_with_a_linked_clone_goes_at_a_later_refresh(self):
        self.templates()
        self.run_it()
        self.node(linked=["9023"])   # a clone of it is still running a job
        self.assertEqual(self.run_it()[0], 0)
        self.assertIsNotNone(self.vm(9023), "Proxmox refused: kept, nothing changed")
        self.assertEqual(self.vm(9024)["cfg"].get("template"), 1)
        self.assertEqual(self.on()["active"], 9024)
        self.assertEqual(self.on()["previous"]["vmid"], 9023)
        self.assertIn(f"VM 9023 ({IMG1}) goes once no linked clone uses it", self.posts[-1][1])
        self.assertFalse([t for a, t in self.posts if a], "no alert: it's waiting, not failing")
        self.assertEqual(self.refresh_again(), 0)
        self.assertIsNotNone(self.vm(9023), "still in use: tried again, refused again")
        self.node(linked=[])
        self.assertEqual(self.refresh_again(), 0)
        self.assertIsNone(self.vm(9023), "the clone's gone: so is the template")
        self.assertIsNone(self.on()["previous"])
        self.assertIn(f"• template runner-ephemeral on {OTHER}: VM 9024 from {IMG2}", pk.summary(self.tree, NOW))

    def test_an_older_template_goes_while_the_manifests_are_behind(self):
        self.templates()
        self.run_it()
        self.node(linked=["9023"])
        self.run_it()   # 9024 from build 2; 9023 still cloned
        self.recorded_build("hello", 3)
        self.node(linked=[])
        self.assertEqual(self.refresh_again(), 0)
        self.assertIsNone(self.vm(9023), "its last clone is gone: so is the older template")
        self.assertEqual((self.on()["active"], self.vm(9024)["image"]), (9024, IMG2), "the current one stays")

    def test_a_new_image_waits_while_the_older_template_is_still_cloned(self):
        self.templates()
        self.run_it()
        self.node(linked=["9023"])
        self.run_it()
        self.posts.clear()
        self.run_it()   # 1.0.0-3: the only free VMID is 9023's, and it's still in use
        self.assertEqual(self.vm(9023)["image"], IMG1, "left as it was")
        self.assertEqual(self.vm(9024)["image"], IMG2)
        self.assertEqual(self.on()["active"], 9024, "the current template stays current")
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn(f"guest runner-ephemeral not refreshed (template): {OTHER}: VM 9023, the older template, isn't "
                      "destroyed yet", alert)
        self.assertIn("still in use by linked cloned", alert)
        self.node(linked=[])
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.vm(9023)["image"], IMG3, "once it's free, the next refresh")

    def test_an_older_template_with_a_volume_no_config_names_stays(self):
        # https://github.com/sethkor/pvebakery/issues/315
        self.templates()
        self.run_it()
        self.node(strays={OTHER: ["local-zfs:vm-9023-disk-4"]})
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.on()["active"], 9024, "the new one is made and current")
        self.assertIsNotNone(self.vm(9023), "the older one isn't destroyed")
        self.assertEqual(self.node()["strays"][OTHER], ["local-zfs:vm-9023-disk-4"])
        self.assertIn("local-zfs:vm-9023-disk-4", self.posts[-1][1])
        self.node(strays={})
        self.assertEqual(self.refresh_again(), 0)
        self.assertIsNone(self.vm(9023))

    def test_a_worker_with_a_volume_no_config_names_keeps_working(self):
        self.pool()
        self.build()
        st = self.guests()
        for w in st["hello-pool"]["workers"].values():   # due by image only, as after a build whose dispatcher stays
            w["want"]["image"] = "img-hello-files-0.9.0-1.qcow2"
        pk.write_json(pk.GUESTS, st)
        self.node(strays={LOCAL: ["local-zfs:vm-9041-disk-4"]})
        n = len(self.calls().splitlines())
        self.refresh_now("hello-pool")
        self.assertEqual(self.node()["strays"][LOCAL], ["local-zfs:vm-9041-disk-4"])
        self.assertNotIn(f"pvesh delete /nodes/{LOCAL}/qemu/9041 ", "\n".join(self.calls().splitlines()[n:]))
        self.assertIn(9041, self.listed(), "refused before it's taken out of the pool")
        self.assertTrue(any(a and "local-zfs:vm-9041-disk-4" in t for a, t in self.posts), self.posts)

    def test_a_volume_only_a_workers_snapshot_names_is_its_own(self):
        self.pool()
        self.build()
        st = self.node()
        st["vms"]["9041"]["snapcfg"] = {"clean": {"vmstate": "local-zfs:vm-9041-state-clean"}}
        st["strays"] = {LOCAL: ["local-zfs:vm-9041-state-clean"]}
        self.node(st)
        self.build()
        self.assertEqual(self.vm(9041)["image"], "img-hello-files-1.0.0-2.qcow2", self.posts[-1][1])

    def test_a_half_made_template_with_a_volume_no_config_names_stays_for_a_look(self):
        self.templates()
        self.run_it()
        self.node(template_fail=True, strays={OTHER: ["local-zfs:vm-9024-disk-4"]})
        self.run_it()
        self.assertIsNotNone(self.vm(9024))
        self.assertEqual(self.node()["strays"][OTHER], ["local-zfs:vm-9024-disk-4"])
        self.assertEqual(self.on()["active"], 9023, "the current one stays")

    def test_a_template_vmid_that_isnt_ours_stops_it_before_anything(self):
        self.templates()
        self.node(others=[{"type": "qemu", "vmid": 9024, "node": OTHER, "tags": "prod", "name": "x"}])
        self.run_it()
        c = self.calls()
        self.assertNotIn("--vmid 9023", c)
        self.assertNotIn("qemu/9024", c.replace("qemu/9024/config", ""))
        self.assertIn(f"VM 9024 isn't a pvebakery-template;runner-ephemeral VM on {OTHER}",
                      [t for a, t in self.posts if a][-1])

    def test_a_template_is_never_a_guest_and_a_guest_never_a_template(self):
        self.templates()
        self.node(others=[{"type": "qemu", "vmid": 9023, "node": OTHER, "tags": "pvebakery-guest;lt-runner-ephemeral",
                           "name": "x"}])
        self.run_it()
        self.assertNotIn(f"delete /nodes/{OTHER}/qemu/9023", self.calls())

    def two_templates_no_row(self):
        """9023 from image 3 (the newer) and 9024 from image 2, which a linked clone uses; then the guests.json row is
        lost and the clone gone. Returns how long the call log is."""
        self.templates()
        self.run_it()
        self.node(linked=["9023"])
        self.run_it()   # 9024 from image 2, 9023 still cloned
        self.node(linked=[])
        self.refresh_again()   # 9023 goes
        self.node(linked=["9024"])
        self.run_it()   # 9023 from image 3, 9024 still cloned
        self.assertEqual((self.vm(9023)["image"], self.vm(9024)["image"]), (IMG3, IMG2))
        st = self.guests()
        del st["runner-ephemeral"]
        pk.write_json(pk.guests_path(), st)
        self.node(linked=[])
        return len(self.calls())

    def test_a_lost_row_finds_the_template_of_the_target_image_again(self):
        # https://github.com/sethkor/pvebakery/issues/316: it destroyed the first VMID's, the one the pool clones
        before = self.two_templates_no_row()
        self.assertEqual(self.refresh_again(), 0)
        c = self.calls()[before:]
        self.assertNotIn(f"delete /nodes/{OTHER}/qemu/9023", c, "the current one never touched")
        self.assertNotIn("/template", c, "nothing made again")
        self.assertEqual((self.on()["active"], self.on()["image"]), (9023, IMG3), "recorded again")
        self.assertEqual(self.refresh_again(), 0)
        self.assertIsNone(self.vm(9024), "the older one goes, as any older one")

    def test_a_lost_row_and_a_new_image_keep_the_newer_template_until_its_made(self):
        self.two_templates_no_row()
        self.node(template_fail=True)
        self.run_it()   # image 4's template fails
        self.assertEqual((self.vm(9023) or {}).get("image"), IMG3, "the newer one stays for the pool")
        self.assertIsNone(self.vm(9024), "the older one's VMID is the one used")
        self.node(template_fail=False)
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.vm(9024)["image"], "img-hello-1.0.0-4.qcow2")
        self.assertEqual(self.on()["active"], 9024)

    def test_a_pin_makes_a_template_from_the_pinned_image(self):
        self.templates()
        self.run_it()
        self.run_it()   # 9024 from 1.0.0-2
        self.tree["launch-templates"]["runner-ephemeral"]["pin"] = IMG1
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.vm(9023)["image"], IMG1)
        self.assertIsNone(self.vm(9024))
        self.assertEqual(self.on()["active"], 9023)

    def test_a_template_that_fails_halfway_is_removed_and_the_current_one_stays(self):
        self.templates()
        self.run_it()
        self.node(template_fail=True)
        self.run_it()
        self.assertIsNone(self.vm(9024), "the half-made one is removed")
        self.assertEqual(self.vm(9023)["cfg"].get("template"), 1)
        self.assertEqual(self.on()["active"], 9023)
        self.assertIn("guest runner-ephemeral not refreshed", [t for a, t in self.posts if a][-1])
        self.node(template_fail=False)
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.vm(9024)["image"], IMG2)

    def test_a_stop_as_a_failed_template_is_destroyed_ends_the_run_once_its_gone(self):
        # https://github.com/sethkor/pvebakery/issues/229
        self.templates()
        self.run_it()
        self.run_it()   # 9024 from image 2; 9023 is gone
        self.tree["launch-templates"]["runner-ephemeral"]["pin"] = IMG1
        self.node(template_fail=["9023"])
        self.stopped_at(f"delete /nodes/{OTHER}/qemu/9023 ")
        self.assertIsNone(self.vm(9023), "destroyed despite the stop")
        self.assertEqual(self.on()["active"], 9024)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest refresh stopped at runner-ephemeral: systemd stopped the run", text)
        self.assertIn("template failed", text, "the first failure is named too")

    def test_each_node_has_its_own_pair_and_one_offline_waits_for_it(self):
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online", "node4": "offline"})
        self.templates(({"node": OTHER, "vmids": [9023, 9024]}, {"node": "node3", "vmids": [9025, 9026]},
                        {"node": "node4", "vmids": [9027, 9028]}))
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((self.vm(9023)["node"], self.vm(9025)["node"]), (OTHER, "node3"), "each on its own node")
        self.assertEqual(self.vm(9025)["cfg"].get("template"), 1)
        self.assertIsNone(self.vm(9027), "node4 is offline: left until it's back")
        self.assertEqual(sorted(self.guests()["runner-ephemeral"]["nodes"]), [OTHER, "node3"])
        self.assertFalse([t for a, t in self.posts if a], "an offline node isn't a failure")
        self.node(linked=["9025"])   # node3's template is still cloned; node2's isn't
        self.run_it()
        self.assertIsNone(self.vm(9023))
        self.assertEqual(self.on(OTHER)["active"], 9024)
        self.assertIsNotNone(self.vm(9025), "kept on node3 only")
        self.assertEqual(self.on("node3")["active"], 9026)
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online", "node4": "online"})
        os.makedirs(self.remote("node4"), exist_ok=True)
        with redirect_stdout(io.StringIO()):
            pk.distribute(self.tree)
        self.assertEqual(self.refresh_again(), 0)
        self.assertEqual(self.vm(9027)["image"], IMG2, "node4 caught up when it's back")
        self.assertEqual(self.vm(9027)["node"], "node4")

    def test_a_proxmox_failure_on_one_node_doesnt_stop_the_others(self):
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.templates(({"node": OTHER, "vmids": [9023, 9024]}, {"node": "node3", "vmids": [9025, 9026]}))
        self.node(template_fail=["9023"])   # node2's `qm template` fails (a CalledProcessError, not a BuildFailed)
        self.run_it()
        self.assertIsNone(self.vm(9023), "the half-made one is removed")
        self.assertEqual(self.vm(9025)["cfg"].get("template"), 1, "node3, after it in the list, still gets its own")
        self.assertEqual(sorted(self.guests()["runner-ephemeral"]["nodes"]), ["node3"])
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn(f"guest runner-ephemeral not refreshed (template): {OTHER}: CalledProcessError", alert)
        self.assertIn(f"(done: template VM 9025 on node3 made from {IMG1})", alert)

    def test_a_refused_image_and_another_failure_on_two_nodes_alert_once(self):
        """One node's image check refuses the image, another node fails some other way: the alert keeps each node's
        own detail, drops only the refused node's "Nothing was changed." and ends once with the current template
        staying."""
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.templates(({"node": OTHER, "vmids": [9023, 9024]}, {"node": "node3", "vmids": [9025, 9026]}))
        self.assertEqual(self.run_it()[0], 0)   # 9023 and 9025 from image 1
        check = pk.check_image

        def refuse_on_other(node, image):
            if node == OTHER:
                raise pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")
            return check(node, image)
        self.patch("check_image", refuse_on_other)
        self.node(template_fail=["9026"])   # node3's `qm template` fails (a CalledProcessError, not a BuildFailed)
        before = len(self.posts)
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        self.assertEqual((self.vm(9023)["image"], self.vm(9025)["image"]), (IMG1, IMG1), "both current templates stay")
        self.assertIsNone(self.vm(9024), "refused: nothing made on node2")
        self.assertIsNone(self.vm(9026), "the half-made one on node3 is removed")
        alerts = [t for a, t in self.posts[before:] if a]
        self.assertEqual(len(alerts), 1, "one alert for both nodes")
        alert = alerts[0]
        self.assertIn(f"guest runner-ephemeral not refreshed (template): {OTHER}: {IMG2} on {OTHER}: planted; "
                      "node3: CalledProcessError: template failed. The current template stays.", alert)
        self.assertEqual(alert.count("The current template stays."), 1, "one ending, not one per node")
        self.assertNotIn("Nothing was changed", alert, "only the refused node's own ending is dropped")
        self.assertNotIn("done:", alert, "neither node made one")
        self.assertNotIn("runner-ephemeral", self.holds(), "a template retries")

    def test_the_cleanup_never_deletes_a_vm_that_isnt_ours(self):
        self.templates()
        self.node(template_fail=True)
        # 9023 is free when the refresh looks (so ours() isn't asked), and someone else's by the time the cleanup runs
        with mock.patch.object(pk.Guest, "ours", lambda g: False):
            self.run_it()
        self.assertIsNotNone(self.vm(9023), "left for a person to look at")
        self.assertNotIn(f"delete /nodes/{OTHER}/qemu/9023", self.calls())

    def test_a_stop_on_a_later_node_logs_what_the_earlier_ones_did(self):
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online", "node4": "online"})
        self.templates(({"node": OTHER, "vmids": [9023, 9024]}, {"node": "node3", "vmids": [9025, 9026]},
                        {"node": "node4", "vmids": [9027, 9028]}))

        def per_node(tree, name, row, image, now, log):
            if row["node"] == OTHER:
                raise pk.BuildFailed("refresh", "image", "not there yet")
            if row["node"] == "node3":
                return "template VM 9025 made"
            raise pk.BuildFailed("stopped", "signal 15", "systemd stopped the run")
        self.patch("refresh_template_node", per_node)
        self.patch("target_image", lambda tree, lt: IMG1)
        said = []
        log = pk.RunLog(said.append)
        with self.assertRaises(pk.BuildFailed) as caught:
            pk.refresh_template(self.tree, "runner-ephemeral", NOW, log)
        self.assertEqual(caught.exception.stage, "stopped")
        self.assertEqual(said, [f"runner-ephemeral: {OTHER}: not there yet", "runner-ephemeral: template VM 9025 made"])

    def test_a_template_vmid_on_another_node_halts_that_nodes_pair_only(self):
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.templates(({"node": OTHER, "vmids": [9023, 9024]}, {"node": "node3", "vmids": [9025, 9026]}))
        self.node(others=[{"type": "qemu", "vmid": 9025, "node": OTHER, "tags": "pvebakery-template;runner-ephemeral",
                           "name": "moved"}])
        self.run_it()
        self.assertEqual(self.vm(9023)["cfg"].get("template"), 1, "node2's pair goes ahead")
        self.assertNotIn("--vmid 9026", self.calls())
        self.assertIn("node3: VM 9025 isn't a pvebakery-template;runner-ephemeral VM on node3",
                      [t for a, t in self.posts if a][-1])
