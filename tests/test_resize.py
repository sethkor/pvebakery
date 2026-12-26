"""A running container's cores, memory and swap set in place by a refresh asked for by name (pvebakery.resize), when
nothing else about it differs from its launch template: hello-ct's CT 9011 on node2 of the stub cluster, whose cgroup
files (the stub's cgroup_dir) follow each config set. What a real node's kernel and pvestatd do isn't tested here."""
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

    def refresh(self, force=True):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW, ("hello-ct",) if force else (), force=force)
        return fails, out.getvalue()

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
                if "set /nodes/node2/lxc/9011/config" in x and any(k in x for k in ("--cores", "--memory", "--swap"))]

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

    def assert_failed(self, *says, step="resize"):
        fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        for x in (f"guest hello-ct not refreshed ({step})", *says):
            self.assertIn(x, text)
        self.assert_never_stopped()
        self.assertNotIn("hello-ct", self.holds(), "never held")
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

    # ---- not this path
    def test_the_scheduled_run_only_reports_it_with_the_command(self):
        self.lt["memoryMiB"] = 1024
        fails, out = self.refresh(force=False)
        self.assertEqual(fails, 0, out)
        self.assertIn("template drift: memoryMiB 512 → 1024", out)
        self.assertIn("`pvebakery refresh hello-ct` applies them now with no restart (set while it runs; "
                      "if a secret changed or has no record, a swap that stops it for about a minute)",
                      self.posts[-1][1])
        self.assertEqual((self.sets(), self.sizes()), ([], (1, 512, 0)))

    def test_with_any_other_difference_or_a_changed_secret_it_is_swapped(self):
        self.lt["memoryMiB"] = 1024
        self.lt["network"] = dict(self.lt["network"], vlan=200)
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertNotEqual(self.cfg()["rootfs"], self.was["rootfs"])
        disk = self.cfg()["rootfs"]
        self.lt["memoryMiB"] = 2048
        with open(os.path.join(self.secrets, "hello-ct-test-secret"), "w", encoding="utf-8") as f:
            f.write("changed\n")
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
        self.assert_failed("failed its health check", "CT 9011 has its old sizes", step="health check")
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
        self.assert_failed(step="health check")   # to cores 1, swapMiB 0
        self.assertNotIn("cores", self.cfg())
        self.assertEqual((int(self.cfg()["swap"]), self.limit("memory.swap.max")), (512, str(512 * MIB)),
                         "written, not deleted: a deleted line would leave the running container none")

    def test_a_limit_the_container_didnt_get_is_a_failure(self):
        self.lt.update(cores=2, memoryMiB=1024)
        self.node(cgroup_stuck=["memory.max"])
        self.assert_failed("it runs with memoryMiB 512, not 1024", "CT 9011 has its old sizes")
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
        text = self.assert_failed("CT 9011 couldn't be checked after its new sizes were refused", step="restore")
        self.assertNotIn("may still have", text)

    def test_a_read_that_fails_after_the_set_isnt_called_a_refusal(self):
        self.lt["memoryMiB"] = 1024

        def mismatch(g, values):
            raise subprocess.CalledProcessError(255, ["pvesh", "get"], "", "no answer")
        self.patch("size_mismatch", mismatch)
        self.assert_failed("CT 9011 may still have the new sizes", "no answer", step="restore")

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
            self.assert_failed("TimeoutExpired", "It still has its old sizes")
        self.assertEqual((self.sizes(), len(self.sets())), ((1, 512, 0), 1), "512 set again")

    def test_a_put_back_that_fails_too_says_so(self):
        self.lt["memoryMiB"] = 1024
        self.node(fail=["9011|ssh-keygen -yf"], ct_set_ok=1)
        text = self.assert_failed("CT 9011 may still have the new sizes", "putting memoryMiB 512 back failed",
                                  "CT is locked (backup)",
                                  "The refresh had failed first: CT 9011 failed its health check",
                                  step="restore")
        self.assertNotIn("still runs", text)

    def test_a_container_that_grew_past_its_old_memory_isnt_squeezed_back(self):
        self.lt["memoryMiB"] = 1024

        def grown(g, command=None):
            self.uses("memory.current", 900 * MIB)
            return False
        with mock.patch.object(pk.CtGuest, "healthy", grown):
            self.assert_failed("it uses 850 MiB of memory now, more than memoryMiB 512", step="restore")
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

    def test_cpu_lists_are_counted(self):
        self.assertEqual([pk.cpu_count(x) for x in ("0", "0-3", "0-3,7", "2,5-6", "")], [1, 4, 5, 3, 0])
