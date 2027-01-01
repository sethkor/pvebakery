"""A running container's cores, memory, swap and CPU weight set in place by a refresh asked for by name or the scheduled
run (pvebakery.resize), when nothing else about it differs from its launch template: hello-ct's CT 9011 on node2 of the
stub cluster, whose cgroup files (the stub's cgroup_dir) follow each config set that changes a value, as Proxmox's do.
What a real node's kernel and pvestatd do isn't tested here."""
import datetime
import io
import os
import shutil
import signal
import subprocess
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _lxc import Lxc
from bakery import NOW, pk

GIB = 2**30
MIB = 2**20


class Resize(Lxc, bakery.RefreshBase):

    def setUp(self):
        super().setUp()
        self.lxc_setUp()
        self.patch("SSH_KEYGEN", shutil.which("ssh-keygen"))
        self.cgroups = os.path.join(self.d, "cgroups")
        self.node(cgroup_dir=self.cgroups)
        self.patch("CGROUP_DIR", self.cgroups)
        self.patch("SIZE_WAIT", 0)
        self.patch("SIZE_POLL", 0.01)
        self.lt = self.tree["launch-templates"]["hello-ct"]
        self.lt.pop("hostname")
        self.enable("hello-ct")
        self.assertEqual(self.run_it()[0], 0)
        self.was = self.node()["cts"]["9011"]["cfg"]
        self.before = len(self.calls())

    def refresh(self, force=True, at=NOW, **kw):
        """By name; <force> False: a build's refresh of its own guests (no window or secret check asked for)."""
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, at, ("hello-ct",) if force else (), force=force, **kw)
        return fails, out.getvalue()

    def scheduled(self, at=NOW, fails=0):
        """The scheduled run (`pvebakery refresh` with no names); returns its output."""
        n, out = self.refresh(force=False, at=at, rotate=True)
        self.assertEqual(n, fails, out)
        return out

    def change_secret(self):
        with open(os.path.join(self.secrets, "hello-ct-test-secret"), "w", encoding="utf-8") as f:
            f.write("changed\n")

    def cfg(self):
        return self.node()["cts"]["9011"]["cfg"]

    def sizes(self):
        return tuple(int(self.cfg()[k]) for k in ("cores", "memory", "swap"))

    def limit(self, name):
        with open(os.path.join(self.cgroups, "lxc", "9011", name), encoding="utf-8") as f:
            return f.read().strip()

    def uses(self, name, value):
        with open(os.path.join(self.cgroups, "lxc", "9011", name), "w", encoding="utf-8") as f:
            f.write(f"{value}\n")

    def sets(self):
        """The config calls that set a size."""
        return [x for x in self.calls()[self.before:].splitlines()
                if "set /nodes/node2/lxc/9011/config" in x
                and any(k in x for k in ("--cores", "--memory", "--swap", "--cpuunits"))]

    def checks(self):
        """How many times CT 9011's health check has run."""
        return sum("ssh-keygen -yf" in sc for n, sc in self.node()["scripts"] if n == "hello-ct-9011")

    def assert_never_stopped(self):
        """The same uptime and the same root filesystem."""
        calls = self.calls()[self.before:]
        for call in ("create /nodes/node2/lxc/9011/status/", "--rootfs", "create /nodes/node2/storage/"):
            self.assertNotIn(call, calls)
        self.assertEqual(self.node()["cts"]["9011"]["status"], "running")
        self.assertEqual(self.cfg()["rootfs"], self.was["rootfs"])
        self.assertNotIn("unused0", self.cfg())

    def assert_failed(self, *says, step="resize", held=False):
        """By name: a ❌, never an image's hold; <held>: recorded, so the scheduled run doesn't try it again."""
        fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        for x in (f"guest hello-ct not refreshed ({step})", *says):
            self.assertIn(x, text)
        self.assert_never_stopped()
        self.assertNotIn("hello-ct", self.holds(), "never an image's hold")
        self.assertEqual("size:hello-ct" in self.holds(), held)
        self.assertEqual("The scheduled run doesn't try these sizes again until" in text, held, text)
        return text

    # ---- applied
    def test_cores_alone_are_set_with_no_restart(self):
        self.lt["cores"] = 2
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertIn("hello-ct: cores 1 → 2 applied to CT 9011 while it ran, with no restart", self.posts[-1][1])
        self.assertEqual((self.sizes(), self.limit("cpuset.cpus.effective")), ((2, 512, 0), "0-1"))
        self.assert_never_stopped()
        self.assertEqual(len(self.sets()), 1)
        self.assertNotIn("drift", self.refresh(force=False)[1], "applied: no drift left")

    def test_memory_alone_is_set_with_no_restart(self):
        self.lt["memoryMiB"] = 1024
        row = self.guests()["hello-ct"]
        checks = self.checks()
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertIn("memoryMiB 512 → 1024: set while it runs (asked for by name)", out)
        self.assertEqual((self.sizes(), self.limit("memory.max")), ((1, 1024, 0), str(GIB)))
        self.assert_never_stopped()
        self.assertEqual(self.guests()["hello-ct"], row, "the same launch")
        self.assertEqual(self.checks(), checks + 1, "its health check ran")

    def test_all_three_go_in_one_call_and_page_cache_isnt_memory_in_use(self):
        self.lt.update(cores=3, memoryMiB=256, swapMiB=128)
        self.uses("memory.current", 500 * MIB)
        self.uses("memory.stat", f"active_file {200 * MIB}\ninactive_file {100 * MIB}")   # 200 MiB in use
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.sizes(), (3, 256, 128))
        self.assertEqual(len(self.sets()), 1)
        self.assert_never_stopped()

    def test_cores_are_waited_for_until_the_node_gives_them(self):
        self.lt["cores"] = 2
        self.patch("SIZE_WAIT", 60)
        self.node(cgroup_stuck=["cpuset.cpus.effective"])   # pvestatd hasn't passed yet
        waits = []

        def sleep(s):
            waits.append(s)
            self.uses("cpuset.cpus.effective", "0,3")
        with mock.patch.object(pk.time, "sleep", sleep):
            fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertTrue(waits)

    def test_more_cores_than_the_node_has_is_all_of_them(self):
        self.lt["cores"] = 16
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual(self.limit("cpuset.cpus.effective"), "0-3")

    # ---- CPU weight
    def weight(self):
        return self.cfg().get("cpuunits"), self.limit("cpu.weight")

    def test_a_cpu_weight_is_set_with_no_restart(self):
        self.assertEqual(self.weight(), (None, "100"), "none in the template: Proxmox's default")
        self.lt["cpuUnits"] = 100
        self.assertNotIn("drift", self.refresh(force=False)[1], "the default by another name")
        self.lt["cpuUnits"] = 50
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertIn("hello-ct: cpuUnits 100 → 50 applied to CT 9011 while it ran, with no restart", self.posts[-1][1])
        self.assertEqual(self.weight(), ("50", "50"))
        self.assertEqual(len(self.sets()), 1)
        self.assert_never_stopped()
        self.assertNotIn("drift", self.refresh(force=False)[1])

    def test_the_scheduled_run_sets_a_cpu_weight_with_the_other_sizes(self):
        self.lt.update(cpuUnits=50, memoryMiB=1024)
        self.scheduled()
        self.assertEqual((self.weight(), self.sizes(), len(self.sets())), (("50", "50"), (1, 1024, 0), 1))
        self.assert_never_stopped()
        self.lt.pop("cpuUnits")   # no longer the template's: left as it is
        self.assertNotIn("drift", self.scheduled())
        self.assertEqual((self.weight(), len(self.sets())), (("50", "50"), 1))

    def test_a_failed_health_check_puts_the_default_cpu_weight_back(self):
        self.lt["cpuUnits"] = 50
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assert_failed("CT 9011 has its old sizes", step="health check", held=True)
        self.assertEqual(self.weight(), ("100", "100"))

    def test_a_cpu_weight_it_didnt_get_is_a_failure(self):
        self.lt["cpuUnits"] = 50
        self.node(cgroup_stuck=["cpu.weight"])
        self.assert_failed("it runs with cpuUnits 100, not 50", held=True)

    def from_cgroup_v1(self):
        """A config with a weight above cgroup v2's highest: it runs with that."""
        st = self.node()
        st["cts"]["9011"]["cfg"]["cpuunits"] = 50000
        self.node(st)
        self.uses("cpu.weight", 10000)

    def test_a_cpu_weight_above_the_kernels_highest_is_put_back_as_that(self):
        self.from_cgroup_v1()
        self.lt["cpuUnits"] = 10000
        self.assertNotIn("drift", self.refresh(force=False)[1], "what it runs with")
        self.lt["cpuUnits"] = 50
        self.node(ct_set_ok=0)
        self.assert_failed("cpuUnits 10000 → 50 not applied to CT 9011", "It still has its old sizes")
        self.assertEqual(self.cfg()["cpuunits"], 50000, "a refused set changed nothing")
        self.node(ct_set_ok=None, fail=["9011|ssh-keygen -yf"])
        self.assert_failed("CT 9011 has its old sizes", step="health check", held=True)
        self.assertEqual(self.weight(), ("10000", "10000"), "what 50000 is set as")

    def test_a_cpu_weight_left_by_a_partly_applied_set_is_named(self):
        """Proxmox writes it before memory, whose failure then leaves the config as it was."""
        for old, other in ((200, 201), (10000, 9999)):
            with self.subTest(old):
                self.lt.update(cpuUnits=old, memoryMiB=512)
                self.assertEqual(self.refresh()[0], 0)
                self.lt.update(cpuUnits=50, memoryMiB=1024)
                self.node(ct_set_partial=1)
                self.assert_failed(f"cpu.weight is 50, not {old}, {self.LEFT}",
                                   f"`pct set 9011 --cpuunits {other} --memory 513 && "
                                   f"pct set 9011 --cpuunits {old} --memory 512`", step="restore", held=True)
                self.assertEqual(self.refresh()[0], 0)
                self.assertEqual((self.weight(), self.holds()), (("50", "50"), {}))

    def test_a_cpu_weight_left_by_a_failed_resize_is_seen_with_no_drift(self):
        """The template goes back to the old weight: only cpu.weight still says otherwise."""
        self.lt["cpuUnits"] = 200
        self.assertEqual(self.refresh()[0], 0)
        self.lt.update(cpuUnits=50, memoryMiB=1024)
        self.node(ct_set_partial=1)
        self.scheduled(fails=1)
        self.lt.update(cpuUnits=200, memoryMiB=512)
        self.by_hand(513, 512)   # memory.high put right, the weight not
        self.scheduled()
        self.assertIn("couldn't be put back", self.posts[-1][1])
        self.assertIn("cpu.weight is 50, not 200, though its config is right", self.posts[-1][1])
        self.assertIn("size:hello-ct", self.holds())
        for n in (201, 200):
            pk.pvesh("set", "/nodes/node2/lxc/9011/config", "--cpuunits", str(n))
        self.scheduled()
        self.assertEqual((self.weight(), self.holds()), (("200", "200"), {}))

    def test_a_killed_runs_cpu_weight_is_checked_by_the_next_one(self):
        self.lt["cpuUnits"] = 50
        self.killed()
        self.assertEqual(self.weight(), ("50", "50"), "no drift left to see")
        self.assertIn("the size an unfinished resize left it is checked now", self.scheduled())
        self.assertEqual(self.holds(), {})

    # ---- not this path
    def test_a_builds_refresh_only_reports_it_with_the_command(self):
        self.lt["memoryMiB"] = 1024
        fails, out = self.refresh(force=False)
        self.assertEqual(fails, 0, out)
        self.assertIn("template drift: memoryMiB 512 → 1024", out)
        self.assertIn("`pvebakery refresh hello-ct` applies them now with no restart (set while it runs; "
                      "if a secret changed or has no record, a swap that stops it for about a minute)",
                      self.posts[-1][1])
        self.assertIn("The scheduled run sets them while it runs", self.posts[-1][1])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_with_any_other_difference_or_a_changed_secret_it_is_swapped(self):
        self.lt["memoryMiB"] = 1024
        self.lt["network"] = dict(self.lt["network"], vlan=200)
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertNotEqual(self.cfg()["rootfs"], self.was["rootfs"])
        disk = self.cfg()["rootfs"]
        self.lt["memoryMiB"] = 2048
        self.change_secret()
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertNotEqual(self.cfg()["rootfs"], disk)
        self.assertEqual(int(self.cfg()["memory"]), 2048)

    def test_with_a_new_image_it_is_swapped(self):
        self.lt["memoryMiB"] = 1024
        self.assertEqual(self.run_it()[0], 0)   # build 2, and its refresh
        self.assertNotEqual(self.cfg()["rootfs"], self.was["rootfs"])
        self.assertEqual(int(self.cfg()["memory"]), 1024)
        self.assertIn("img-hello-ct-1.0.0-2", self.guests()["hello-ct"]["image"])

    def test_a_secret_that_cant_be_read_fails_it_before_anything(self):
        self.lt["memoryMiB"] = 1024
        os.remove(os.path.join(self.secrets, "hello-ct-test-secret"))
        self.assert_failed(step="secrets")
        self.assertEqual(self.sets(), [])

    def test_a_fingerprint_key_that_cant_be_read_fails_it_too(self):
        self.lt["memoryMiB"] = 1024
        self.patch("fingerprint_key", lambda make=True: None)
        self.assert_failed("whether a secret changed can't be told; nothing changed", step="secrets")
        self.assertEqual(self.sets(), [])

    def test_a_stopped_container_is_left_alone(self):
        self.lt["memoryMiB"] = 1024
        st = self.node()
        st["cts"]["9011"]["status"] = "stopped"
        self.node(st)
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    # ---- refused, nothing changed
    def test_less_memory_than_it_uses_is_refused_with_both_numbers(self):
        self.lt["memoryMiB"] = 256
        self.uses("memory.current", 450 * MIB)   # 50 MiB of it page cache
        self.assert_failed("it uses 400 MiB of memory now, more than memoryMiB 256. Nothing changed")
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))
        self.assertIn("template drift: memoryMiB 512 → 256", self.refresh(force=False)[1], "still reported")

    def test_less_swap_than_it_uses_is_refused_too(self):
        self.lt["swapMiB"] = 512
        self.assertEqual(self.refresh()[0], 0)
        self.before = len(self.calls())
        self.lt["swapMiB"] = 0
        self.uses("memory.swap.current", 5 * MIB + 1)
        self.assert_failed("it uses 6 MiB of swap now, more than swapMiB 0. Nothing changed")
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 512)))

    def test_a_cgroup_it_cant_read_changes_nothing(self):
        self.lt["memoryMiB"] = 1024
        os.remove(os.path.join(self.cgroups, "lxc", "9011", "memory.max"))
        self.assert_failed("CT 9011's sizes not read", "nothing changed")
        self.assertEqual(self.sets(), [])

    # ---- put back
    def test_a_failed_health_check_puts_the_old_sizes_back(self):
        self.lt.update(cores=2, memoryMiB=1024)
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assert_failed("failed its health check", "CT 9011 has its old sizes", step="health check",
                           held=True)
        self.assertEqual((self.sizes(), self.limit("memory.max"), self.limit("cpuset.cpus.effective")),
                         ((1, 512, 0), str(512 * MIB), "0-0"))
        self.node(fail=[])
        self.assertIn("template drift: cores 1 → 2, memoryMiB 512 → 1024", self.refresh(force=False)[1])

    def test_lines_it_didnt_have_go_back_to_what_they_meant(self):
        st = self.node()
        del st["cts"]["9011"]["cfg"]["cores"]   # every host core
        del st["cts"]["9011"]["cfg"]["swap"]    # Proxmox's 512
        self.node(st)
        self.uses("cpuset.cpus.effective", "0-3")
        self.uses("memory.swap.max", 512 * MIB)
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assert_failed(step="health check", held=True)   # to cores 1, swapMiB 0
        self.assertNotIn("cores", self.cfg())
        self.assertEqual((int(self.cfg()["swap"]), self.limit("memory.swap.max")), (512, str(512 * MIB)),
                         "written, not deleted: a deleted line would leave the running container none")

    def test_a_limit_the_container_didnt_get_is_a_failure(self):
        self.lt.update(cores=2, memoryMiB=1024)
        self.node(cgroup_stuck=["memory.max"])
        self.assert_failed("it runs with memoryMiB 512, not 1024", "CT 9011 has its old sizes", held=True)
        self.assertEqual(self.sizes(), (1, 512, 0))

    def test_a_refused_set_leaves_it_as_it_was(self):
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_ok=0)
        self.assert_failed("memoryMiB 512 → 1024 not applied to CT 9011", "CT is locked (backup)",
                           "It still has its old sizes")
        self.assertEqual((self.sizes(), len(self.sets())), ((1, 512, 0), 1), "nothing to put back")

    def test_a_refused_set_it_cant_check_doesnt_claim_the_new_sizes(self):
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_ok=0)
        real, reads = pk.cgroup_sizes, []

        def cgroup_sizes(g):
            reads.append(1)
            if len(reads) > 1:   # after the check before the set
                raise RuntimeError("its cgroup can't be read")
            return real(g)
        self.patch("cgroup_sizes", cgroup_sizes)
        text = self.assert_failed("CT 9011 couldn't be checked after its new sizes were refused", step="restore",
                                  held=True)
        self.assertNotIn("may still have", text)

    def test_a_read_that_fails_after_the_set_isnt_called_a_refusal(self):
        self.lt["memoryMiB"] = 1024

        def mismatch(g, values):
            raise subprocess.CalledProcessError(255, ["pvesh", "get"], "", "no answer")
        self.patch("size_mismatch", mismatch)
        self.assert_failed("CT 9011 may still have the new sizes", "no answer", step="restore", held=True)

    def test_a_set_that_timed_out_is_followed_by_the_old_sizes(self):
        """It may still land on the container's node, so an unchanged config isn't taken for an answer."""
        self.lt["memoryMiB"] = 1024
        real, late = pk.subprocess.run, []

        def run(argv, *a, **kw):
            if "--memory" in argv and not late:
                late.append(1)
                raise pk.subprocess.TimeoutExpired(argv, 120)
            return real(argv, *a, **kw)
        with mock.patch.object(pk.subprocess, "run", run):
            self.assert_failed("TimeoutExpired", "It still has its old sizes", held=True)
        self.assertEqual((self.sizes(), len(self.sets())), ((1, 512, 0), 1), "512 set again")

    def test_a_put_back_that_fails_too_says_so(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"], ct_set_ok=1)
        text = self.assert_failed("CT 9011 may still have the new sizes", "putting memoryMiB 512 back failed",
                                  "CT is locked (backup)",
                                  "The refresh had failed first: CT 9011 failed its health check",
                                  step="restore", held=True)
        self.assertNotIn("still runs", text)

    def test_a_container_that_grew_past_its_old_memory_isnt_squeezed_back(self):
        self.lt["memoryMiB"] = 1024

        def grown(g, command=None):
            self.uses("memory.current", 900 * MIB)
            return False
        with mock.patch.object(pk.CtGuest, "healthy", grown):
            self.assert_failed("it uses 850 MiB of memory now, more than memoryMiB 512", step="restore",
                               held=True)
        self.assertEqual(self.sizes(), (1, 1024, 0))

    def test_a_stop_after_the_set_puts_the_old_sizes_back_and_ends_the_run(self):
        self.lt["memoryMiB"] = 1024
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with mock.patch.object(pk.CtGuest, "healthy", lambda g: signal.raise_signal(signal.SIGTERM)), \
                    self.assertRaises(pk.BuildFailed) as cm:
                self.refresh()
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertIn("CT 9011 has its old sizes", self.posts[-1][1])
        self.assertEqual((self.sizes(), self.limit("memory.max")), ((1, 512, 0), str(512 * MIB)))
        self.assert_never_stopped()
        self.assertNotIn("size:hello-ct", self.holds(), "cut short, not failed: tried again")

    # ---- the scheduled run
    def test_the_scheduled_run_sets_them_and_says_so(self):
        self.lt.update(cores=2, memoryMiB=1024)
        before, checks = len(self.posts), self.checks()
        self.scheduled()
        self.assertEqual([(a, t) for a, t in self.posts[before:]],
                         [(False, ":white_check_mark: hello-ct: cores 1 → 2, memoryMiB 512 → 1024 applied to CT 9011 "
                                  "while it ran, with no restart (the scheduled run)")], "and no drift warning first")
        self.assertEqual((self.sizes(), self.limit("memory.max")), ((2, 1024, 0), str(GIB)))
        self.assertEqual((len(self.sets()), self.checks()), (1, checks + 1))
        self.assert_never_stopped()
        self.assertNotIn("drift", self.scheduled())
        self.assertEqual((len(self.sets()), len(self.posts) - before), (1, 1), "once")

    def test_a_size_changed_by_hand_goes_back_to_the_templates(self):
        st = self.node()
        st["cts"]["9011"]["cfg"]["memory"] = 2048
        self.node(st)
        self.uses("memory.max", 2 * GIB)
        self.scheduled()
        self.assertEqual((self.sizes(), self.limit("memory.max")), ((1, 512, 0), str(512 * MIB)))
        self.assertIn("memoryMiB 2048 → 512 applied", self.posts[-1][1])

    def test_only_in_its_window_and_not_with_a_disabled_template(self):
        self.lt.update(memoryMiB=1024, refreshWindow="03:00-04:00")
        self.assertIn("refresh hello-ct: outside its window 03:00-04:00; at the next one", self.scheduled())
        self.lt["enabled"] = False
        self.scheduled(NOW.replace(hour=3, minute=30))
        self.assertEqual(self.sets(), [])
        self.lt["enabled"] = True
        self.scheduled(NOW.replace(hour=3, minute=30))
        self.assertEqual(self.sizes(), (1, 1024, 0))

    def test_a_pinned_container_and_a_busy_one_get_them_too(self):
        self.lt.update(memoryMiB=1024, pin=self.guests()["hello-ct"]["image"], idleCheck={"command": "busy-now"})
        self.node(fail=["9011|busy-now"])
        out = self.scheduled()
        self.assertEqual(self.sizes(), (1, 1024, 0))
        self.assertNotIn("isn't idle", out, "nothing is interrupted, so it isn't asked")
        self.assert_never_stopped()

    def test_with_a_new_image_due_the_scheduled_run_only_swaps(self):
        self.lt["enabled"] = False
        self.assertEqual(self.run_it()[0], 0)   # build 2, the guest left on 1
        self.lt.update(enabled=True, memoryMiB=1024)
        self.before = len(self.calls())
        self.scheduled()
        self.assertNotEqual(self.cfg()["rootfs"], self.was["rootfs"])
        self.assertEqual(int(self.cfg()["memory"]), 1024)
        self.assertEqual(self.calls()[self.before:].count("--memory 1024"), 1, "with the swap, not on its own first")

    def test_another_difference_is_only_reported(self):
        self.lt["memoryMiB"] = 1024
        self.lt["network"] = dict(self.lt["network"], vlan=200)
        self.scheduled()
        self.assertIn("Nothing changes a running guest by itself", self.posts[-1][1])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_a_changed_secret_that_is_only_notified_doesnt_hold_them_up(self):
        self.lt["memoryMiB"] = 1024
        self.change_secret()
        before = len(self.posts)
        self.scheduled(NOW + datetime.timedelta(days=1))   # secrets are checked once a day, the launch's included
        texts = [t for _, t in self.posts[before:]]
        self.assertTrue(any("test-secret" in t and "not applied" in t for t in texts), texts)
        self.assertEqual(self.sizes(), (1, 1024, 0))
        self.assert_never_stopped()

    def test_a_size_is_set_while_the_nodes_manifests_are_behind(self):
        """Another runner built hello-ct since: the new image waits for its manifest, the size doesn't."""
        st = self.state()
        st["hello-ct"]["build"] = 2
        pk.write_json(pk.STATE, st)
        self.lt.update(memoryMiB=1024)
        out = self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertEqual(self.sizes(), (1, 1024, 0), out)
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")

    def test_a_secret_rotation_applies_them_with_its_swap(self):
        self.lt.update(memoryMiB=1024, secretRotation="auto")
        self.change_secret()
        self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertNotEqual(self.cfg()["rootfs"], self.was["rootfs"])
        self.assertEqual(int(self.cfg()["memory"]), 1024)
        self.assertEqual(self.calls()[self.before:].count("--memory 1024"), 1, "one path, not a resize and a swap")

    def size_warnings(self, since):
        """The ⚠️ posted since <since> that say this container's memory isn't its template's 1024."""
        return [t for alert, t in self.posts[since:]
                if t.startswith(":warning: guest hello-ct:") and "memoryMiB 512 → 1024" in t]

    def test_a_size_a_failed_rotation_would_have_applied_is_reported(self):
        """The rotation's swap applies the size, so nothing else does in that run: when it fails, that's said."""
        day = NOW + datetime.timedelta(days=1)
        self.lt.update(memoryMiB=1024, secretRotation="auto")
        self.change_secret()
        node, self.lt["node"] = self.lt["node"], "node9"   # offline: refused before the swap
        before = len(self.posts)
        self.scheduled(day, fails=1)
        self.assertTrue(any("(a secret rotation)" in t for _, t in self.posts[before:]), self.posts[before:])
        found = self.size_warnings(before)
        self.assertEqual(len(found), 1, self.posts[before:])
        self.assertIn("secret rotation", found[0])
        self.assertIn("`pvebakery refresh hello-ct`", found[0])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))
        self.lt["node"] = node
        self.scheduled(day + datetime.timedelta(hours=1))   # secrets already checked that day: the size goes in
        self.assertEqual(self.sizes(), (1, 1024, 0))
        self.assertEqual(len(self.size_warnings(before)), 1)

    def test_a_size_whose_rotation_cant_read_its_secret_again_is_reported(self):
        self.lt.update(memoryMiB=1024, secretRotation="auto")
        self.change_secret()
        real, reads = pk.read_secrets, []

        def read(lt, log):
            reads.append(lt["name"])
            if len(reads) > 1:   # the rotation check read it; the swap can't
                raise pk.SecretUnavailable(lt["name"], "s", "vault", "a/b", "no such item", temporary=False)
            return real(lt, log)

        self.patch("read_secrets", read)
        before = len(self.posts)
        self.scheduled(NOW + datetime.timedelta(days=1), fails=1)
        self.assertEqual(len(reads), 2)
        self.assertEqual(len(self.size_warnings(before)), 1, self.posts[before:])
        self.assert_never_stopped()

    def test_a_size_whose_rotation_was_put_back_is_reported(self):
        self.lt.update(memoryMiB=1024, secretRotation="auto")
        self.change_secret()
        self.node(fail=["9011|ssh-keygen -yf"])
        before = len(self.posts)
        self.scheduled(NOW + datetime.timedelta(days=1), fails=1)
        self.assertEqual(self.sizes(), (1, 512, 0), "the old size back with the old root filesystem")
        self.assertEqual(len(self.size_warnings(before)), 1, self.posts[before:])

    def test_a_failed_rotation_with_another_difference_is_one_drift_warning(self):
        """Another field differs too, so the up-to-date pass's own warning has named the size already."""
        self.lt.update(memoryMiB=1024, secretRotation="auto", node="node9")
        self.lt["network"] = dict(self.lt["network"], vlan=200)
        self.change_secret()
        before = len(self.posts)
        self.scheduled(NOW + datetime.timedelta(days=1), fails=1)
        self.assertEqual(len(self.size_warnings(before)), 1, self.posts[before:])
        self.assertIn("network.vlan", self.size_warnings(before)[0])

    def test_the_scheduled_run_leaves_a_stopped_container_alone(self):
        self.lt["memoryMiB"] = 1024
        st = self.node()
        st["cts"]["9011"]["status"] = "stopped"
        self.node(st)
        before = len(self.posts)
        self.scheduled()
        self.assertEqual((self.sets(), self.posts[before:]), ([], []))

    def test_a_swap_size_taken_out_of_the_template_stays_as_it_is(self):
        self.lt.pop("swapMiB")
        self.assertNotIn("drift", self.scheduled())
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_a_failed_scheduled_resize_is_held_and_warned_about_once_a_day(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"])
        self.scheduled(fails=1)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        for x in ("guest hello-ct not refreshed (health check)", "CT 9011 has its old sizes",
                  "The scheduled run doesn't try these sizes again until the launch template or the image changes "
                  "(`pvebakery refresh hello-ct` tries them now)"):
            self.assertIn(x, text)
        self.assertNotIn("Held", text)
        self.assertEqual(list(self.holds()), ["size:hello-ct"], "not an image's hold: the up-to-date pass runs on")
        self.assertEqual((self.sizes(), len(self.sets())), ((1, 512, 0), 2), "set, and put back")
        before = len(self.posts)
        for _ in range(2):
            self.scheduled()
        self.assertEqual(len(self.sets()), 2, "not tried again")
        self.assertEqual(len(self.posts) - before, 1, "once a day")
        self.assertIn("Setting them while it runs failed at health check", self.posts[-1][1])
        self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertEqual(len(self.posts) - before, 2, "and the next day")
        self.node(fail=[])
        self.lt["memoryMiB"] = 768   # a template change ends it
        self.scheduled()
        self.assertEqual((self.sizes(), self.holds()), ((1, 768, 0), {}))

    def test_a_refresh_by_name_ends_a_held_resize(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"])
        self.scheduled(fails=1)
        self.node(fail=[])
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual((self.sizes(), self.holds()), ((1, 1024, 0), {}))

    def test_one_that_failed_by_name_isnt_repeated_by_the_scheduled_run(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assert_failed(step="health check", held=True)
        n = len(self.sets())
        self.scheduled()
        self.assertEqual(len(self.sets()), n)

    def test_a_failed_rotation_and_a_resize_dont_share_a_record(self):
        rotation = {"rotation": "digest", "image": self.guests()["hello-ct"]["image"], "step": "health check",
                    "at": "2026-10-15T02:00:00Z"}
        pk.write_json(pk.holds_path(), {"hello-ct": rotation})
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"])
        self.scheduled(fails=1)
        self.assertEqual(self.holds()["hello-ct"], rotation)
        self.node(fail=[])
        self.lt["memoryMiB"] = 768
        self.scheduled()
        self.assertEqual(self.holds(), {"hello-ct": rotation}, "its values aren't tried again")

    def test_a_size_that_doesnt_fit_is_a_warning_a_day_and_tried_again(self):
        self.lt["memoryMiB"] = 256
        self.uses("memory.current", 450 * MIB)
        before = len(self.posts)
        self.scheduled()
        self.scheduled()
        self.assertEqual(len(self.posts) - before, 1)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn(":warning: guest hello-ct: memoryMiB 512 → 256 not applied to CT 9011: it uses 400 MiB of memory "
                      "now, more than memoryMiB 256. Nothing changed. Each scheduled run tries again", text)
        self.assertEqual((self.sets(), pk.load_json(pk.holds_path())), ([], {}))
        self.uses("memory.current", 100 * MIB)
        self.scheduled()
        self.assertEqual(self.sizes(), (1, 256, 0))

    def test_a_locked_container_is_tried_again_by_the_next_run(self):
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_ok=0)
        self.scheduled()
        self.assertIn("CT is locked (backup)", self.posts[-1][1])
        self.assertTrue(self.posts[-1][1].startswith(":warning:"))
        self.assertEqual(self.sizes(), (1, 512, 0))
        self.node(ct_set_ok=None)
        self.scheduled()
        self.assertEqual(self.sizes(), (1, 1024, 0))

    def killed(self):
        """The scheduled run in a forked child that dies like SIGKILL (no except, no finally) after the sizes are set,
        as its health check begins."""
        pid = os.fork()
        if not pid:
            try:
                with mock.patch.object(pk.CtGuest, "healthy", lambda g: os._exit(9)):
                    self.scheduled()
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 9)
        self.assertEqual(self.holds()["size:hello-ct"]["step"], "started")

    def test_a_killed_runs_size_is_checked_by_the_next_one(self):
        self.lt["memoryMiB"] = 1024
        self.killed()
        self.assertEqual(self.sizes(), (1, 1024, 0), "no drift left to see")
        before, checks = len(self.posts), self.checks()
        out = self.scheduled()
        self.assertIn("the size an unfinished resize left it is checked now", out)
        self.assertEqual((self.checks(), self.holds(), len(self.posts)), (checks + 1, {}, before))
        self.scheduled()
        self.assertEqual(self.checks(), checks + 1, "once")

    def test_a_killed_runs_size_that_fails_its_check_is_a_warning_a_day(self):
        self.lt["memoryMiB"] = 1024
        self.killed()
        self.node(fail=["9011|ssh-keygen -yf"])
        before = len(self.posts)
        self.scheduled()
        self.scheduled()
        self.assertEqual(len(self.posts) - before, 1)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        for x in ("from a resize that was cut off", "it fails its health check", "It had memoryMiB 512 before"):
            self.assertIn(x, text)
        self.node(fail=[])
        self.scheduled()
        self.assertEqual(self.holds(), {})

    def test_nothing_is_set_if_the_record_cant_be_written(self):
        self.lt["memoryMiB"] = 1024
        real = pk.write_json

        def write_json(path, data):
            if path == pk.holds_path():
                raise OSError(30, "Read-only file system")
            return real(path, data)
        self.patch("write_json", write_json)
        self.scheduled()
        self.assertIn("holds.json can't be written", self.posts[-1][1])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_a_scheduled_put_back_that_fails_is_checked_again(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"], ct_set_ok=1)
        self.scheduled(fails=1)
        self.assertIn("CT 9011 may still have the new sizes", self.posts[-1][1])
        self.assertEqual((self.sizes(), self.holds()["size:hello-ct"]["step"]), ((1, 1024, 0), "restore"))
        self.scheduled()
        self.assertIn("a resize that failed and couldn't be put back", self.posts[-1][1])
        self.node(fail=[], ct_set_ok=None)
        self.scheduled()
        self.assertEqual(self.holds(), {})

    LEFT = "memory.high is 1016 MiB, not 508, though its config is right"

    def by_hand(self, *sizes):
        for mib in sizes:
            pk.pvesh("set", "/nodes/node2/lxc/9011/config", "--memory", str(mib))

    def test_a_partly_applied_set_isnt_called_put_back(self):
        """memory.high alone changed: neither the config nor memory.max shows it, and Proxmox ignores a set of 512."""
        self.lt["memoryMiB"] = 1024
        high = self.limit("memory.high")
        self.node(ct_set_partial=1)
        self.scheduled(fails=1)
        text = self.posts[-1][1]
        for x in ("CT 9011 still has part of the new sizes", self.LEFT,
                  "on node2: `pct set 9011 --memory 513 && pct set 9011 --memory 512`"):
            self.assertIn(x, text)
        self.assertNotIn("has its old sizes", text)
        self.assertEqual((self.sizes(), self.holds()["size:hello-ct"]["step"]), ((1, 512, 0), "restore"))
        self.assertEqual(len(self.sets()), 1, "no set that would be ignored")
        self.scheduled()
        self.assertIn(f"It still has part of a resize that failed: {self.LEFT}", self.posts[-1][1])
        self.assertEqual(len(self.sets()), 1, "not tried every night")
        self.by_hand(512)
        self.assertNotEqual(self.limit("memory.high"), high, "ignored")
        self.by_hand(513, 512)
        self.assertEqual(self.limit("memory.high"), high)
        before = len(self.posts)
        self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertEqual(len(self.posts) - before, 1, "the drift alone")
        self.assertNotIn("memory.high", self.posts[-1][1])

    def test_a_partly_applied_swap_limit_is_named_too(self):
        self.lt.update(memoryMiB=1024, swapMiB=256)
        self.node(ct_set_partial=1)
        self.assert_failed("memory.swap.max is 256 MiB, not 0, " + self.LEFT,
                           "`pct set 9011 --memory 513 --swap 1 && pct set 9011 --memory 512 --swap 0`",
                           step="restore", held=True)

    def test_a_partly_applied_line_it_didnt_have_is_put_back(self):
        """No swap line: Proxmox has nothing to compare the old size with, so it sets it."""
        st = self.node()
        del st["cts"]["9011"]["cfg"]["swap"]
        self.node(st)
        self.uses("memory.swap.max", 512 * MIB)
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_partial=1)
        self.assert_failed(self.LEFT, step="restore", held=True)
        self.assertEqual((self.limit("memory.swap.max"), int(self.cfg()["swap"])), (str(512 * MIB), 512))

    def test_a_limit_left_by_a_failed_resize_is_seen_with_no_drift(self):
        """The template goes back to the old size: only memory.high still says otherwise."""
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_partial=1)
        self.scheduled(fails=1)
        self.lt["memoryMiB"] = 512
        self.scheduled()
        self.assertIn("couldn't be put back", self.posts[-1][1])
        self.assertIn(self.LEFT, self.posts[-1][1])
        self.assertIn("size:hello-ct", self.holds())
        self.by_hand(513, 512)
        self.scheduled()
        self.assertEqual(self.holds(), {})

    def test_a_second_refused_try_doesnt_take_the_left_limit_for_the_old_one(self):
        self.lt["memoryMiB"] = 1024
        self.node(ct_set_partial=2)
        for _ in range(2):
            self.assert_failed(self.LEFT, step="restore", held=True)
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual((self.sizes(), self.limit("memory.high"), self.holds()), ((1, 1024, 0), str(1016 * MIB), {}))

    def test_a_container_that_never_had_a_memory_high_isnt_called_wrong(self):
        """Started by an older Proxmox."""
        self.uses("memory.high", "max")
        self.lt["swapMiB"] = 256
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assert_failed("CT 9011 has its old sizes", step="health check", held=True)
        self.assertEqual(self.limit("memory.high"), "max")

    def test_a_health_check_that_fails_as_it_boots_isnt_a_warning_yet(self):
        self.lt["memoryMiB"] = 1024
        self.killed()
        self.node(fail=["9011|ssh-keygen -yf"])
        before = len(self.posts)
        for uptime, posts in ((60, 0), (3600, 1)):
            st = self.node()
            st["cts"]["9011"]["uptime"] = uptime
            self.node(st)
            self.scheduled()
            self.assertEqual(len(self.posts) - before, posts)
            self.assertIn("size:hello-ct", self.holds())

    def test_a_killed_runs_size_is_checked_while_a_swap_waits_too(self):
        self.lt["memoryMiB"] = 1024
        self.killed()
        self.lt["enabled"] = False
        self.assertEqual(self.run_it()[0], 0)   # build 2, the guest left on 1
        self.lt.update(enabled=True, idleCheck={"command": "busy-now"})
        self.node(fail=["9011|busy-now", "9011|ssh-keygen -yf"])
        self.scheduled()
        self.assertIn("from a resize that was cut off", self.posts[-1][1])
        self.node(fail=["9011|busy-now"])
        self.assertIn("the size an unfinished resize left it is checked now", self.scheduled())
        self.assertNotIn("size:hello-ct", self.holds())

    def test_a_busy_containers_rotation_waits_but_its_size_doesnt(self):
        self.lt.update(memoryMiB=1024, secretRotation="auto", idleCheck={"command": "busy-now"})
        self.change_secret()
        self.node(fail=["9011|busy-now"])
        self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertEqual(self.sizes(), (1, 1024, 0))
        self.assert_never_stopped()
        self.assertEqual(pk.load_json(pk.idle_path())["hello-ct"]["skips"], 1, "the rotation still waits")

    def test_its_failed_resize_isnt_recorded_as_the_rotations(self):
        self.lt.update(memoryMiB=1024, secretRotation="auto", idleCheck={"command": "busy-now"})
        self.change_secret()
        self.node(fail=["9011|busy-now", "9011|ssh-keygen -yf"])
        self.scheduled(NOW + datetime.timedelta(days=1), fails=1)
        self.assertEqual(list(self.holds()), ["size:hello-ct"])
        self.assertNotIn("a secret rotation", self.posts[-1][1])

    def test_a_template_that_goes_back_ends_a_held_resize(self):
        """B fails, A again, then B: tried again, whether the run that found no drift was scheduled or by name."""
        for size, force in ((1024, False), (2048, True)):
            was = self.lt["memoryMiB"]
            self.lt["memoryMiB"] = size
            self.node(fail=["9011|ssh-keygen -yf"])
            self.scheduled(fails=1)
            self.assertIn("size:hello-ct", self.holds())
            self.lt["memoryMiB"] = was
            self.node(fail=[])
            self.assertEqual(self.refresh(force=force, rotate=not force)[0], 0)
            self.assertEqual(self.holds(), {})
            self.lt["memoryMiB"] = size
            self.scheduled()
            self.assertEqual(self.sizes(), (1, size, 0))

    def test_a_size_waiting_for_a_busy_or_held_swap_is_reported(self):
        self.lt["enabled"] = False
        self.assertEqual(self.run_it()[0], 0)   # build 2, the guest left on 1
        self.lt.update(enabled=True, memoryMiB=1024, idleCheck={"command": "busy-now"})
        self.node(fail=["9011|busy-now"])
        self.before, before = len(self.calls()), len(self.posts)
        self.scheduled()
        self.scheduled()
        self.assertEqual(len(self.posts) - before, 1, "once a day")
        self.assertIn("(memoryMiB 512 → 1024) and waits for its swap onto img-hello-ct-1.0.0-2.tar.zst, which waits "
                      "until the guest is idle", self.posts[-1][1])
        self.assertTrue(pk.set_hold(self.tree, "hello-ct", self.lt, "health check", NOW, pk.RunLog(lambda text: None)))
        self.scheduled(NOW + datetime.timedelta(days=1))
        self.assertIn("which is held", self.posts[-1][1])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_cpu_lists_are_counted(self):
        self.assertEqual([pk.cpu_count(x) for x in ("0", "0-3", "0-3,7", "2,5-6", "")], [1, 4, 5, 3, 0])
