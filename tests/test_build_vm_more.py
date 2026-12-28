"""A VM image's build on a stub node, second half: clean-up of leftovers and staging, free space and back-offs,
building on the infrastructure's preferred node, step scripts and timeouts, distribution's limits, a tree that fails
its checks, resolved sources (the runner's release and a pinned one), a pipeline with component files and a test
secret, the daily run and weekly summary, baselines, and the security-fix trigger. test_build_vm.py has the rest."""
import base64
import copy
import dataclasses
import datetime
import errno
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import RUNNER_SHA, SECRET, SECRET_TEXT, SRCS, Helpers
from bakery import LOCAL, NOW, OTHER, SOURCES, VM_PARENT, patch, pk

RUNNER = "github-actions-runner"   # the pipeline, its recipe and its component


class BuildMore(Helpers, bakery.BuildBase):
    def test_destroy_skips_a_leftover_lock(self):
        self.run_it()
        self.assertRegex(self.calls(), r"qm destroy 99\d\d --purge 1 --destroy-unreferenced-disks 1 --skiplock 1")

    def test_staging_leftovers_are_swept(self):
        staging = os.path.join(os.path.dirname(pk.IMPORT_DIR), "staging")
        os.makedirs(staging)
        with open(os.path.join(staging, "img-hello-1.0.0-9.qcow2.part"), "w", encoding="utf-8") as f:
            f.write("from a run killed outright")
        os.makedirs(os.path.join(staging, "stray-dir"))
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(os.listdir(staging), [])
        self.assertIn("leftover staging file img-hello-1.0.0-9.qcow2.part: removed", out)
        self.assertIn("leftover staging file stray-dir: removed", out)

    def test_too_little_space_fails_before_anything_is_written_and_is_retried(self):
        self.node(avail=5 * 2**30)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertNotIn("qm create", self.calls())
        self.assertIn("failed at setup (free space)", self.posts[-1][1])
        self.assertIn("Retries from 08:00Z (6 h back-off), or by hand", self.posts[-1][1])   # 18:00 local
        self.assertNotIn("failed", self.state().get("hello", {}), "not recorded: retried after the back-off")
        self.assertEqual(self.backoffs(), {"hello": {"at": "2026-10-16T02:00Z", "stage": "setup free space"}})
        self.assertNotIn("backoff", self.state().get("hello", {}), "not in state.json: a revert ignores the file")
        self.assertEqual(pk.plan(self.tree, pk.load_state(pk.STATE), SRCS, NOW)[0][1], "backing off",
                         "not on every run")
        self.node(avail=100 * 2**30)
        rc, out = self.run_it()   # by hand (or after the 6 h): builds, and the back-off goes with the good build
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.backoffs(), {})

    def test_an_unreadable_backoff_file_is_ignored(self):
        os.makedirs(os.path.dirname(pk.STATE), exist_ok=True)
        for bad in ("{truncated", '{"hello": {"at": "soon", "stage": "setup parent"}}', "[]"):
            with open(pk.backoff_path(pk.STATE), "w", encoding="utf-8") as f:
                f.write(bad)
            out = io.StringIO()
            with mock.patch.object(sys, "stderr", out):
                self.assertNotIn("backoff", pk.load_state(pk.STATE).get("hello", {}), bad)
            self.assertIn("backoff.json ignored", out.getvalue(), bad)

    def test_a_recorded_failure_ends_the_back_off_and_says_when_it_retries(self):
        self.node(avail=5 * 2**30)
        self.run_it()
        self.node(avail=100 * 2**30)
        self.tree["infrastructure"]["default"] = {**self.tree["infrastructure"]["default"], "node": "elsewhere"}
        self.run_it()
        self.assertEqual(self.backoffs(), {})
        self.assertIn("Retries when an input changes, or by hand", self.posts[-1][1])

    def test_a_source_down_retries_at_the_next_apply(self):
        with mock.patch.object(pk, "resolve", side_effect=OSError("down")):
            rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("Retries at the next run, or by hand", self.posts[-1][1])
        self.assertEqual(self.backoffs(), {}, "the dry run waits for a source by itself")

    def test_a_cached_parent_that_isnt_the_indexs_fails_the_build(self):
        with open(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"]), "ab") as f:   # cached by name, so reused by name
            f.write(b"planted")
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at setup (parent)", self.posts[-1][1])
        self.assertIn("isn't the index's", self.posts[-1][1])
        self.assertIn("deleted, so the next run downloads it again", self.posts[-1][1])
        self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])))
        self.assertNotIn("failed", self.state().get("hello", {}), "not recorded: backed off, then fetched again")
        self.assertNotIn("qm create", self.calls())

    def sha256_parent(self):
        """The VM parent as a sha256 upstream's (Ubuntu's SHA256SUMS): its descriptor's checksum sha256, and the
        resolved build carrying only a sha256 of the cached file."""
        p = pk.BUILTIN["debian-13-genericcloud"]
        sha256 = hashlib.sha256(b"PARENT").hexdigest()
        self.parent = {k: v for k, v in VM_PARENT.items() if k != "sha512"} | {"sha256": sha256}
        return mock.patch.dict(pk.BUILTIN, {p.name: dataclasses.replace(p, checksum="sha256")})

    def parent_in_manifest(self):
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            return json.load(f)["parent"]

    def test_a_sha256_parent_builds_and_its_manifest_keeps_a_local_sha512(self):
        """The cached file is checked with the parent's own algorithm, so it isn't deleted and backed off on every
        build; the manifest's parent.sha512 is pvebakery's own sha512 of it, never the upstream's sha256."""
        with self.sha256_parent():
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])), "kept: it matched")
        backoffs = self.backoffs() if os.path.exists(pk.backoff_path(pk.STATE)) else {}
        self.assertNotIn("hello", backoffs, "not backed off")
        want = {"source": "debian-13-genericcloud", "version": VM_PARENT["version"], "file": VM_PARENT["file"],
                "sha512": hashlib.sha512(b"PARENT").hexdigest()}
        self.assertEqual(self.parent_in_manifest(), want)

    def test_a_sha256_parent_on_another_node_is_hashed_there(self):
        self.on_other()
        with self.sha256_parent():
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertIn(f"root@{OTHER} sha256sum ", c, "checked with the parent's algorithm")
        self.assertIn(f"root@{OTHER} sha512sum ", c, "and hashed once more for the manifest")
        self.assertEqual(self.parent_in_manifest()["sha512"], hashlib.sha512(b"PARENT").hexdigest())

    def test_a_sha256_parent_that_isnt_the_indexs_fails_the_build(self):
        with open(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"]), "ab") as f:
            f.write(b"planted")
        with self.sha256_parent():
            rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at setup (parent)", self.posts[-1][1])
        self.assertRegex(self.posts[-1][1], r"sha256 [0-9a-f]{12}… isn't the index's [0-9a-f]{12}…")
        self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])))
        self.assertNotIn("qm create", self.calls())

    def test_the_parents_check_refuses_output_that_isnt_a_digest(self):
        """Not a mismatch: nothing deleted, and backed off rather than recorded."""
        with mock.patch.object(pk.module("common"), "digest", return_value="not a digest"):
            rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("not readable to check (ValueError)", self.posts[-1][1])
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"])), "never deleted on bad output")
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup parent")

    def test_the_parents_check_on_another_node_refuses_output_that_isnt_a_digest(self):
        self.on_other(bad_sum=[OTHER])
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("not readable to check (ValueError)", self.posts[-1][1])
        self.assertTrue(os.path.exists(os.path.join(self.d, "nodes", OTHER, "import", VM_PARENT["file"])),
                        "never deleted on bad output")
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup parent")

    # ---- an Ubuntu parent
    def ubuntu(self, keep=None, keep_updates=None):
        """Pipeline hello-ubuntu enabled (recipe keepSnapd <keep>, keepAutoUpdates <keep_updates>, each unset for None),
        its parent the Ubuntu cloud image, cached here."""
        self.tree["pipelines"]["hello-ubuntu"] = {**bakery.tree()["pipelines"]["hello-ubuntu"], "enabled": True}
        if keep is not None:
            self.tree["recipes"]["hello-ubuntu"]["1.0.0"]["keepSnapd"] = keep
        if keep_updates is not None:
            self.tree["recipes"]["hello-ubuntu"]["1.0.0"]["keepAutoUpdates"] = keep_updates
        f = "ubuntu-24.04-server-cloudimg-amd64-20261017.qcow2"
        with open(os.path.join(pk.IMPORT_DIR, f), "wb") as fh:
            fh.write(b"UBUNTU")
        self.parent = {"version": "20261017", "file": f, "sha256": hashlib.sha256(b"UBUNTU").hexdigest(),
                       "url": "https://cloud-images.ubuntu.com/releases/noble/release-20261017/"
                              "ubuntu-24.04-server-cloudimg-amd64.img"}
        return f

    def no_updates_script(self):
        """The build's no-updates step as the instance ran it (inside the exec wrapper)."""
        return next(sc for n, sc in self.node()["scripts"] if "apt-daily.timer" in sc)

    def test_keep_auto_updates_leaves_the_parents_updates_and_still_purges_snapd(self):
        """keepAutoUpdates: true on the Ubuntu cloud image: the no-updates step only says so and purges snapd; nothing
        masked, unattended-upgrades left."""
        self.ubuntu(keep_updates=True)
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        sc = next(sc for n, sc in self.node()["scripts"] if "keepAutoUpdates: true" in sc)
        self.assertIn(pk.no_updates("ubuntu-24.04-server-cloudimg", {"keepAutoUpdates": True}), sc)
        self.assertIn("purge -y -q snapd", sc)
        for word in ("apt-daily.timer", "systemctl mask", "unattended-upgrades"):
            self.assertNotIn(word, sc)
        # the test instance boots with them live: held there, before its first test phase
        tst = self.scripts("test")
        hold = [i for i, x in enumerate(tst) if pk.TEST_HOLD_APT in x]
        first = next(i for i, x in enumerate(tst) if "http://127.0.0.1:" in x)
        self.assertEqual(len(hold), 1, "held once, in the test instance")
        self.assertLess(hold[0], first, "before the first test phase")
        self.assertFalse(any(pk.TEST_HOLD_APT in x for x in self.scripts("build")), "never in the build instance")

    def test_without_keep_auto_updates_the_test_instance_isnt_held(self):
        """keepAutoUpdates unset: the image has apt's timers masked, so the test instance has nothing to hold."""
        self.ubuntu()
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        self.assertFalse(any("apt-daily.timer" in x for x in self.scripts("test")))

    def test_a_hold_that_fails_fails_the_test_stage(self):
        """keepAutoUpdates: true, and apt's own run still going (the hold exits 1): the build fails at test, before
        any test phase ran."""
        self.ubuntu(keep_updates=True)
        self.node(fail=["test|apt's own run still going"])
        rc, out = self.run_it("hello-ubuntu")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("failed at test (apt's timers)", self.posts[-1][1])
        self.assertFalse(any("http://127.0.0.1:" in x for x in self.scripts("test")), "no test phase ran")

    def test_an_ubuntu_parent_builds_masks_its_fetchers_and_purges_snapd(self):
        f = self.ubuntu()
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), rf"qm create 99\d\d .*{re.escape(f)}")
        sc = self.no_updates_script()
        self.assertIn(pk.no_updates("ubuntu-24.04-server-cloudimg", {}), sc)
        self.assertIn("ua-timer.service", sc)
        self.assertIn("purge -y -q snapd", sc)
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual(m["parent"], {"source": "ubuntu-24.04-server-cloudimg", "version": "20261017", "file": f,
                                       "sha512": hashlib.sha512(b"UBUNTU").hexdigest()})
        self.assertEqual(m["cves"], {"fixable": 2, "high": 1, "remote": 1, "pro": 1,
                                     "scanner": "oscap oval eval, Canonical USN OVAL"}, "the stub's OVAL extract")
        self.assertEqual(sum("oscap oval eval" in sc for sc in self.scripts("test")), 1, "scanned in the test instance")
        self.assertFalse(any("oscap" in sc for sc in self.scripts("build")), "never in the build instance")
        self.assertIn("2 CVEs with a fix (1 high)", self.posts[-1][1])
        self.assertEqual(pk.security_name(self.tree, "hello-ubuntu"), "ubuntu-security")

    def test_an_ubuntu_26_04_parent_builds_with_its_own_security_index(self):
        """hello-ubuntu26: Ubuntu 26.04's cloud image, the same Ubuntu steps as 24.04's (fetchers masked, snapd purged,
        the OVAL scan), matched against resolute-security, never noble's."""
        self.tree["pipelines"]["hello-ubuntu26"] = {**bakery.tree()["pipelines"]["hello-ubuntu26"], "enabled": True}
        f = "ubuntu-26.04-server-cloudimg-amd64-20261212.qcow2"
        with open(os.path.join(pk.IMPORT_DIR, f), "wb") as fh:
            fh.write(b"RESOLUTE")
        self.parent = {"version": "20261212", "file": f, "sha256": hashlib.sha256(b"RESOLUTE").hexdigest(),
                       "url": "https://cloud-images.ubuntu.com/releases/resolute/release-20261212/"
                              "ubuntu-26.04-server-cloudimg-amd64.img"}
        rc, out = self.run_it("hello-ubuntu26")
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), rf"qm create 99\d\d .*{re.escape(f)}")
        sc = self.no_updates_script()
        self.assertIn(pk.no_updates("ubuntu-26.04-server-cloudimg", {}), sc)
        self.assertIn("ua-timer.service", sc)
        self.assertIn("purge -y -q snapd", sc)
        self.assertEqual(sum("oscap oval eval" in sc for sc in self.scripts("test")), 1, "scanned in the test instance")
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu26", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["parent"]["source"], m["parent"]["version"]), ("ubuntu-26.04-server-cloudimg", "20261212"))
        self.assertEqual(pk.security_name(self.tree, "hello-ubuntu26"), "ubuntu-resolute-security")

    def test_an_ubuntu_oval_scan_it_cant_read_is_unknown(self):
        """The OVAL scan failing (no OVAL file, a stale one, a notice evaluated as error: the extract exits 3) or its
        output not parsing is recorded as unknown, never zero, and the image is still published."""
        self.ubuntu()
        self.node(fail=["test|oscap oval eval"])
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["cves"]["unknown"], "failed")
        self.assertIn("CVEs unknown (scan didn't run)", self.posts[-1][1])

    def test_an_ubuntu_oval_scan_with_odd_output_is_unparsed(self):
        self.ubuntu()
        self.node(oval_out="Evaluation done.\n")
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            cves = json.load(fh)["cves"]
        self.assertEqual((cves["unknown"], cves["scanner"]), ("unparsed", "oscap oval eval, Canonical USN OVAL"))

    def test_an_ubuntu_oval_scan_the_agent_lost_is_unknown_and_the_agent_waited_for(self):
        """The scan killed out of memory with the guest agent (its cgroup), which systemd restarts: exec-status answers
        "PID <n> does not exist". Recorded as unknown, naming memory, never a build failure; the agent is waited for
        again before the reset measurement uses it."""
        self.ubuntu()
        self.node(lost=["oscap oval eval"])
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["cves"]["unknown"], m["cves"]["scanner"]),
                         ("failed", "oscap oval eval, Canonical USN OVAL"))
        self.assertIn("killed, likely out of memory", m["cves"]["error"])
        self.assertIn("memoryMiB of at least 2048", m["cves"]["error"])
        self.assertIn("CVEs unknown (scan didn't run)", self.posts[-1][1])
        self.assertIn("median", m["reset"], "the reset measured after the agent answered again")
        c = self.calls()
        lost = c.rindex("agent/exec-status")
        self.assertRegex(c[lost:], r"qm agent \d+ ping", "the agent waited for after it lost the scan")

    def test_an_agent_losing_any_other_step_still_fails_the_build(self):
        self.ubuntu()
        self.node(lost=["apt-daily.timer"])   # the build's no-updates step
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 1, out)
        self.assertIn("image pipeline hello-ubuntu failed at build", self.posts[-1][1])
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json")))

    def test_a_stop_while_waiting_for_the_agent_after_a_lost_scan_ends_the_run(self):
        """systemd stopping the run (BuildFailed stage "stopped", raised by the signal handler into whatever runs)
        while cve_scan waits for the agent after it lost the scan, or while measure_reset runs: raised, never logged
        and carried on to publish."""
        stop = pk.BuildFailed("stopped", "signal 15", "stopped by systemd")
        lost = pk.AgentError(1, ["qm"], "", "VM 9900: test-cve-scan: Agent error: PID 812 does not exist")

        class Inst:
            vmid = 9900
            def exec(self, *a, **k):
                raise lost
            def wait_agent(self, *a, **k):
                raise stop
            def shutdown(self, *a, **k):
                raise stop

        class Log:
            def line(self, *a):
                pass
            step = line

        with self.assertRaises(pk.BuildFailed) as c:
            pk.cve_scan(Inst(), "ubuntu-24.04-server-cloudimg", Log())
        self.assertIs(c.exception, stop)
        with self.assertRaises(pk.BuildFailed) as c:
            pk.measure_reset(Inst(), Log())
        self.assertIs(c.exception, stop)
        other = pk.BuildFailed("test", "reset", "guest agent not answering")
        Inst.wait_agent = lambda self, *a, **k: (_ for _ in ()).throw(other)
        self.assertEqual(pk.cve_scan(Inst(), "ubuntu-24.04-server-cloudimg", Log())["unknown"], "failed",
                         "an agent that doesn't come back is still only a failed scan")

    def test_an_ubuntu_oval_scan_killed_by_sigkill_is_unknown_naming_memory(self):
        """oscap killed out of memory with the agent still there: the script's exit 137."""
        self.ubuntu()
        self.node(codes={"oscap oval eval": 137})
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "images", "hello-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            cves = json.load(fh)["cves"]
        self.assertEqual(cves["unknown"], "failed")
        self.assertEqual(cves["error"], "exit 137: the scan was killed, likely out of memory: the test instance needs "
                                        "memoryMiB of at least 2048")

    def test_an_ubuntu_recipe_can_keep_snapd(self):
        self.ubuntu(keep=True)
        rc, out = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 0, out)
        sc = self.no_updates_script()
        self.assertNotIn("snapd", sc)
        self.assertIn("ua-timer.service", sc, "the other fetchers are masked all the same")

    def test_a_snapd_purge_that_fails_fails_the_build(self):
        """The step itself refuses a purge that would take other packages with it (exit 1): the build fails there."""
        self.ubuntu()
        self.node(fail=["build|purge -y -q snapd"])
        rc, _ = self.run_it("hello-ubuntu")
        self.assertEqual(rc, 1)
        self.assertIn("failed at build (no in-place updates)", self.posts[-1][1])

    def run_almalinux(self, **recipe):
        """hello-almalinux's pipeline enabled and run on the stub, its parent cached, its recipe with <recipe>'s keys
        set; the test instance's OVAL scan and the baseline answered. Returns run_it's (rc, out)."""
        self.tree["pipelines"]["hello-almalinux"] = {**bakery.tree()["pipelines"]["hello-almalinux"], "enabled": True}
        self.tree["recipes"]["hello-almalinux"]["1.0.0"].update(recipe)
        src = SOURCES["almalinux-10-genericcloud"]
        f = src["file"]
        with open(os.path.join(pk.IMPORT_DIR, f), "wb") as fh:
            fh.write(b"ALMA")
        self.parent = {"version": src["version"], "file": f, "sha256": hashlib.sha256(b"ALMA").hexdigest(),
                       "url": src["url"]}
        rpmdb = "/usr/lib/sysimage/rpm/rpmdb.sqlite"
        self.node(oval_out="oval 2026-12-09T23:11:00 10 1200 2\n"
                           "alsa ALSA-2026:1234 free CVE-2026-1111:high:N\n"
                           "alsa ALSA-2026:1240 free CVE-2026-2222:medium:L\nend 2\n",
                  baseline_sums=f"aaaa  /usr/bin/bash\ncccc  {rpmdb}\ndddd  {rpmdb}-wal\neeee  {rpmdb}-shm\n",
                  baseline_meta=f"f 755 0 0\0/usr/bin/bash\0\0f 644 0 0\0{rpmdb}\0\0f 644 0 0\0{rpmdb}-wal\0\0"
                                f"f 644 0 0\0{rpmdb}-shm\0\0")
        return self.run_it("hello-almalinux")

    def test_an_almalinux_vm_from_its_genericcloud_image(self):
        """hello-almalinux: AlmaLinux's GenericCloud image as the parent, the rpm family's steps in a VM (dnf upgrade,
        the kernel check and old kernels' removal, the hello component, dnf's no-updates step, the seal with its
        restorecon, rpm's package list and owner check), the ALSA OVAL scan in the test instance, and the baseline
        skipping what cloud-init and NetworkManager write at a guest's first boot
        (https://github.com/sethkor/pvebakery/issues/115)."""
        rc, out = self.run_almalinux()
        self.assertEqual(rc, 0, out)
        src = SOURCES["almalinux-10-genericcloud"]
        f = src["file"]
        rpmdb = "/usr/lib/sysimage/rpm/rpmdb.sqlite"
        self.assertRegex(self.calls(), rf"qm create 99\d\d .*{re.escape(f)}")
        with open(pk.SNIPPET_FILE, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), pk.USER_DATA, "EL_AGENT's user data, as every VM build's")
        build, tst = self.scripts("build"), self.scripts("test")
        rpm = pk.FAMILIES["rpm"]
        steps = [next((n for n, x in (("upgrade", rpm.upgrade), ("kernel", rpm.kernel_boots),
                                      ("old-kernels", rpm.old_kernels)) if x in sc), "other") for sc in build]
        self.assertEqual(steps[:3], ["upgrade", "kernel", "old-kernels"], "dnf upgrade, then one kernel")
        self.assertFalse(any(pk.FAMILIES["deb"].upgrade in sc for sc in build), "not apt's")
        self.assertNotIn("qm reboot", self.calls(), "the stub's kernel is the one it boots")
        self.assertTrue(any("hello from pvebakery on AlmaLinux" in sc for sc in tst), "the recipe's greeting, tested")
        nu = next(sc for sc in build if "dnf-makecache.timer" in sc)
        self.assertIn(pk.no_updates("almalinux-10-genericcloud", {}), nu)
        for deb in ("apt-daily.timer", "snapd"):
            self.assertNotIn(deb, nu)
        seal = next(sc for sc in build if "cloud-init clean" in sc)
        self.assertIn(rpm.seal, seal, "dnf's VM seal")
        self.assertIn(pk.MASK_COCKPIT, seal, "cockpit.socket masked: no keepCockpit")
        self.assertIn("restorecon", seal)
        self.assertTrue(any(rpm.package_list in sc for sc in build), "rpm's package list")
        self.assertTrue(any(rpm.owned_check.split("@DIR@")[0] in sc for sc in build), "rpm's config dir owner check")
        self.assertEqual(sum("oscap oval eval" in sc for sc in tst), 1, "scanned in the test instance")
        self.assertTrue(any("org.almalinux.alsa" in sc for sc in tst), "with AlmaLinux's ALSA OVAL")
        self.assertFalse(any("oscap" in sc for sc in build), "never in the build instance")
        self.assertFalse(any("debsecan" in sc for sc in tst + build))
        with open(os.path.join(pk.LIB, "images", "hello-almalinux", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual(m["kind"], "vm")
        self.assertNotIn("agentPermissive", m, "the default (permissive) isn't recorded")
        self.assertEqual(m["parent"], {"source": "almalinux-10-genericcloud", "version": src["version"], "file": f,
                                       "sha512": hashlib.sha512(b"ALMA").hexdigest()})
        for x in ("bash 5.2.26-6.el10", "python3 3.12.11-2.el10"):
            self.assertIn(x, m["packages"], "rpm's package list, in the manifest")
        self.assertEqual(m["cves"]["scanner"], "oscap oval eval, AlmaLinux ALSA OVAL")
        self.assertEqual((m["cves"]["fixable"], m["cves"]["high"], m["cves"]["remote"]), (2, 1, 1))
        for skip in pk.BASELINE_SKIP_VM_DISTRO["almalinux"]:
            self.assertIn(skip, m["baseline"]["skip"])
        # rpm's sqlite -shm (https://github.com/sethkor/pvebakery/issues/168): its exact path in the skip-shm rules,
        # left out of both lists; its database and the WAL stay audited, content and all
        self.assertEqual(m["baseline"]["skipShm"], [f"{rpmdb}-shm"])
        self.assertNotIn(f"{rpmdb}-shm", m["baseline"]["skip"], "not a path skip")
        with open(os.path.join(pk.LIB, "baselines", m["baseline"]["file"]), "rb") as fh:
            head, _, meta = gzip.decompress(fh.read()).partition(b"\n# meta\n")
        self.assertTrue(head.startswith(b"# pvebakery baseline v4\n"), head[:40])
        self.assertEqual(m["baseline"]["format"], 4, "a skip-shm rule: v4")
        self.assertIn(f"\n# skip-link:\n# skip-shm: {rpmdb}-shm\n".encode(), head)
        self.assertNotIn(b"eeee", head, "no sum for the -shm")
        self.assertTrue(head.endswith(f"\ncccc  {rpmdb}\ndddd  {rpmdb}-wal".encode()), head[-80:])
        self.assertEqual([p for _, p, _ in pk.meta_records(meta)],
                         [b"/usr/bin/bash", rpmdb.encode(), f"{rpmdb}-wal".encode()])
        self.assertEqual(self.state()["hello-almalinux"]["sources"]["almalinux-10-genericcloud"], src["version"])
        self.assertEqual(pk.security_name(self.tree, "hello-almalinux"), "almalinux-security")
        self.assertEqual(self.node()["vms"], {}, "both destroyed")

    def test_keep_cockpit_leaves_the_socket_in_an_almalinux_image(self):
        """keepCockpit: true on hello-almalinux: the seal is dnf's VM seal with the cockpit.socket mask said and left
        out (https://github.com/sethkor/pvebakery/issues/186); kdump is still masked and the build passes."""
        rc, out = self.run_almalinux(keepCockpit=True)
        self.assertEqual(rc, 0, out)
        seal = next(sc for sc in self.scripts("build") if "cloud-init clean" in sc)
        self.assertIn(pk.vm_seal(pk.SEAL_DNF, {"keepCockpit": True}), seal)
        self.assertIn(pk.KEEP_COCKPIT, seal)
        self.assertNotIn("systemctl mask cockpit.socket", seal)
        self.assertIn(pk.MASK_KDUMP, seal)

    def test_keep_kdump_leaves_kdump_in_an_almalinux_image(self):
        """keepKdump: true on hello-almalinux: the seal is dnf's VM seal with the kdump mask and crashkernel= removal
        said and left out (https://github.com/sethkor/pvebakery/issues/189); cockpit is still masked."""
        rc, out = self.run_almalinux(keepKdump=True)
        self.assertEqual(rc, 0, out)
        seal = next(sc for sc in self.scripts("build") if "cloud-init clean" in sc)
        self.assertIn(pk.vm_seal(pk.SEAL_DNF, {"keepKdump": True}), seal)
        self.assertIn(pk.KEEP_KDUMP, seal)
        self.assertNotIn("systemctl mask kdump.service", seal)
        self.assertNotIn("grubby", seal)
        self.assertIn(pk.MASK_COCKPIT, seal)

    def test_agent_permissive_false_confines_the_agent_in_an_almalinux_image(self):
        """agentPermissive: false on hello-almalinux: the seal puts the agent's allow-list and SELinux domain back
        (AGENT_CONFINED), and the build, its test stage included (whose instance lifts the list again), passes."""
        rc, out = self.run_almalinux(agentPermissive=False)
        self.assertEqual(rc, 0, out)
        seal = next(sc for sc in self.scripts("build") if "cloud-init clean" in sc)
        self.assertIn(pk.vm_seal(pk.SEAL_DNF, {"agentPermissive": False}), seal)
        self.assertIn(pk.AGENT_CONFINED, seal)
        with open(os.path.join(pk.LIB, "images", "hello-almalinux", "1.0.0-1.json"), encoding="utf-8") as fh:
            self.assertIs(json.load(fh)["agentPermissive"], False, "recorded in the manifest, for an audit")

    def test_a_debian_parents_no_updates_step_is_unchanged(self):
        self.run_it()
        sc = self.no_updates_script()
        self.assertIn(pk.NO_UPDATES, sc)
        for ubuntu in ("motd-news", "snapd", "ua-timer"):
            self.assertNotIn(ubuntu, sc)

    def test_a_parent_download_failing_is_transient(self):
        os.remove(os.path.join(pk.IMPORT_DIR, VM_PARENT["file"]))   # not cached on this node; the stub can't download it
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at setup (parent)", self.posts[-1][1])
        self.assertNotIn("failed", self.state().get("hello", {}), "not recorded: retried after the back-off")
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup parent")

    def test_a_pipeline_for_another_node_fails_once_and_is_recorded(self):
        self.tree["infrastructure"]["default"] = {**self.tree["infrastructure"]["default"], "node": "elsewhere"}
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        state = self.state()
        self.assertEqual(state["hello"]["failed"]["stage"], "setup node")
        self.assertNotIn("download-url", self.calls(), "nothing downloaded for a pipeline this runner can't build")
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "failed", "not started again")

    # Builds on the infrastructure's preferredNode (node2), else here (the runner)
    def test_a_build_on_the_preferred_node_is_tested_there_and_published_here(self):
        self.on_other()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertEqual(len(re.findall(rf"root@{OTHER} timeout .* qm create 99\d\d ", c)), 2,
                         "the build and the test instance")
        self.assertIn(f"root@{OTHER} qemu-img convert -f raw -O qcow2", c, "exported there")
        self.assertIn(f"root@{OTHER} cat " + os.path.join(os.path.dirname(pk.IMPORT_DIR), "staging"), c)
        self.assertEqual(len(re.findall(r"(?m)^qm create 99", c)), 2, "no other (the stub logs the forwarded ones)")
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, "img-hello-1.0.0-1.qcow2")), "published here")
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["node"], OTHER, "the manifest says where it was built")
        self.assertIn(":white_check_mark:", self.posts[-1][1])
        with open(os.path.join(self.d, "nodes", OTHER, "snippets", "pvebakery-user.yml"), encoding="utf-8") as a:
            self.assertEqual(a.read(), pk.USER_DATA, "the build node gets pvebakery's cloud-init user data first")

    def test_the_cloud_init_user_data_is_pvebakerys_and_put_back_each_build(self):
        """Nothing for the site to install: each VM build writes it, over a copy changed by hand."""
        os.makedirs(os.path.dirname(pk.SNIPPET_FILE), exist_ok=True)
        with open(pk.SNIPPET_FILE, "w", encoding="utf-8") as f:
            f.write("#cloud-config\nruncmd: [[touch, /changed]]\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("differed from pvebakery's cloud-init user data; replaced", out, "said, not silent")
        with open(pk.SNIPPET_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), pk.USER_DATA)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("replaced (naming.snippet", out, "its own copy: nothing to say")
        self.assertTrue(pk.USER_DATA.startswith("#cloud-config\n"))
        self.assertIn("qemu-guest-agent", pk.USER_DATA)
        self.assertIn("ssh_pwauth: false", pk.USER_DATA)

    def test_the_preferred_node_offline_builds_here(self):
        self.builds_here({LOCAL: "online", OTHER: "offline"})

    def test_the_preferred_node_not_in_the_cluster_builds_here(self):
        self.builds_here({LOCAL: "online"})

    def test_the_preferred_node_short_of_space_builds_here(self):
        self.on_other(avail={OTHER: 2**30})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotRegex(self.calls(), rf"root@{OTHER} .*qm create")

    def test_the_preferred_node_lost_mid_build_isnt_recorded(self):
        self.on_other(lost_at={OTHER: "qemu-img convert"})
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn(f"{OTHER}, the build node, went away mid-build: not recorded", self.posts[-1][1])
        self.assertNotIn("failed", self.state().get("hello", {}), "the next run builds again")
        self.assertFalse(any(f.startswith("img-hello") for f in os.listdir(pk.IMPORT_DIR)), "nothing published")

    def test_an_image_that_comes_back_changed_isnt_published(self):
        self.on_other(corrupt_back=[OTHER])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at publish (copy)", self.posts[-1][1])
        self.assertFalse(any(f.startswith("img-hello") for f in os.listdir(pk.IMPORT_DIR)))
        self.assertEqual(self.state()["hello"]["failed"]["stage"], "publish copy", "recorded: node2 is still there")

    def test_scripts_run_from_a_file_with_stdin_closed(self):
        self.run_it()
        build = self.scripts("build")
        self.assertTrue(all("<<'BAKE_EOF_" in sc and 'bash "$f" </dev/null' in sc for sc in build), build[0])

    def test_a_step_that_times_out_aborts_whatever_onfailure_says(self):
        step = self.tree["components"]["hello"]["1.0.0"]["phases"][0]["steps"][0]
        step.update(onFailure="Continue", timeoutSeconds=1)
        self.node(hang=["mkdir -p '/var/www/hello'"])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at build (hello PageDirectory)", self.posts[-1][1])
        self.assertIn("timed out", self.posts[-1][1])

    def test_reboot_honours_its_timeout(self):
        comp = self.tree["components"]["hello"]["1.0.0"]
        comp["phases"][0]["steps"].append({"name": "Restart", "action": "Reboot", "inputs": {"delaySeconds": 0}})
        self.run_it()
        self.assertIn(f"qm reboot 9900 --timeout {pk.SHUTDOWN_TIMEOUT}", self.calls())

    def build_steps(self):
        """The build instance's scripts in order, each named by the step it is (upgrade, kernel, old-kernels, other)."""
        names = {pk.UPGRADE: "upgrade", pk.KERNEL_BOOTS_DEB: "kernel", pk.OLD_KERNELS_DEB: "old-kernels"}
        return [next((n for script, n in names.items() if script in sc), "other")   # exec wraps each in a heredoc
                for sc in self.scripts("build")]

    def test_each_family_has_its_own_kernel_steps(self):
        """deb's and rpm's VM builds check the kernel and remove the old ones; apk's only checks (one kernel)
        (https://github.com/sethkor/pvebakery/issues/140)."""
        self.assertEqual((pk.FAMILIES["rpm"].kernel_boots, pk.FAMILIES["rpm"].old_kernels),
                         (pk.KERNEL_BOOTS_DNF, pk.OLD_KERNELS_DNF))
        self.assertEqual((pk.FAMILIES["deb"].kernel_boots, pk.FAMILIES["deb"].old_kernels),
                         (pk.KERNEL_BOOTS_DEB, pk.OLD_KERNELS_DEB))
        self.assertEqual((pk.FAMILIES["apk"].kernel_boots, pk.FAMILIES["apk"].old_kernels), (pk.KERNEL_BOOTS_APK, ""))
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.build_steps()[:3], ["upgrade", "kernel", "old-kernels"], "a deb VM build runs both")

    def test_an_apk_family_vm_puts_bash_in_through_sh_first(self):
        """The apk family's VM build (the deb parent given apk's profile: the stub runs it otherwise unchanged,
        https://github.com/sethkor/pvebakery/issues/151): its bootstrap through sh once the agent is up, then apk's
        upgrade and kernel check, no old-kernels step (apk keeps one kernel), apk's package list, owned check and VM
        seal; the test instance runs no bootstrap."""
        patch(self, "family_of", lambda parent: pk.FAMILIES["apk"], module="integrity")
        cls = pk.module("instance").Instance
        orig, shells = cls.exec, []

        def spy(inst, script, *a, **kw):
            shells.append((script, kw.get("shell", "bash")))
            return orig(inst, script, *a, **kw)
        p = mock.patch.object(cls, "exec", spy)
        p.start()
        self.addCleanup(p.stop)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        apk = pk.FAMILIES["apk"]
        self.assertEqual([s for s, sh in shells if sh != "bash"], [apk.bootstrap], "only the bootstrap, through sh")
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertIn(apk.bootstrap, build[0], "the bootstrap first")
        self.assertIn(apk.upgrade, build[1])
        self.assertIn(apk.kernel_boots, build[2])
        self.assertNotIn("qm reboot", self.calls(), "the stub's kernel's modules are there")
        self.assertFalse(any(pk.OLD_KERNELS_DNF in sc for sc in build))
        for x in (apk.package_list, apk.owned_check.split("@DIR@")[0], apk.seal):
            self.assertTrue(any(x in sc for sc in build), x[:60])
        self.assertFalse(any(pk.SEAL in sc for sc in build), "not apt's seal")
        self.assertFalse(any(apk.bootstrap in sc for sc in tst))

    def test_a_new_kernel_is_booted_and_the_old_ones_removed_before_the_components(self):
        self.node(codes={"|| exit 10": 10})   # the bootloader's default isn't the running kernel
        real, at = pk.Instance.reboot, []

        def reboot(inst):   # which of the build instance's scripts had run when it restarted
            at.append(self.build_steps())
            real(inst)
        with mock.patch.object(pk.Instance, "reboot", reboot):
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        steps = self.build_steps()
        self.assertEqual(steps[:3], ["upgrade", "kernel", "old-kernels"], steps)
        self.assertEqual(at, [["upgrade", "kernel"]], "one restart, between the check and the removal")
        self.assertIn("build-restart: ok (into the upgraded kernel)", out)

    def test_no_restart_when_the_running_kernel_is_the_one_it_boots(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.build_steps()[:3], ["upgrade", "kernel", "old-kernels"])
        self.assertNotIn("qm reboot", self.calls())

    def fake_tools(self, fakes, system=False):
        """A directory of fake commands ({name: bash body}) on PATH, alone or (<system>) before /usr/bin and /bin;
        returns (directory, env)."""
        d = os.path.join(self.d, f"fake-{len(os.listdir(self.d))}")
        os.makedirs(d)
        for name, body in fakes.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\n" + body + "\n")
            os.chmod(os.path.join(d, name), 0o755)
        return d, dict(os.environ, PATH=d + (":/usr/bin:/bin" if system else ""))

    def upgrade_dnf(self, agent_installed, pulls=""):
        """UPGRADE_DNF under bash with fake cloud-init, rpm and dnf: rpm -qa lists a package database, and the agent's
        own upgrade adds <pulls> to it (a package new to the image). Returns (exit code, stderr, dnf's calls)."""
        db = os.path.join(self.d, "db")
        with open(db, "w", encoding="utf-8") as f:
            f.write("bash\nqemu-guest-agent\n" if agent_installed else "bash\n")
        calls = os.path.join(self.d, "dnf-calls")
        _, env = self.fake_tools({
            "cloud-init": "exit 0",
            "rpm": f'case "$1" in -q) grep -qx "$2" "{db}";; -qa) cat "{db}";; esac',
            "dnf": f'echo "$*" >> "{calls}"\n'
                   f'case "$*" in *noscripts*) [ -z "{pulls}" ] || echo "{pulls}" >> "{db}";; esac'}, system=True)
        r = subprocess.run(["/bin/bash", "-c", pk.UPGRADE_DNF], capture_output=True, text=True, timeout=30, env=env)
        with open(calls, encoding="utf-8") as f:
            got = f.read().splitlines()
        os.remove(calls)
        return r.returncode, r.stderr, got

    def test_the_dnf_upgrade_holds_the_agents_restart(self):
        """EL's agent package restarts the agent on an upgrade, which would stop the upgrade running under it: the
        rest is upgraded first, the agent on its own after, without its scriptlets
        (https://github.com/sethkor/pvebakery/issues/115). No agent installed (a container): only the first. One
        that installs a package new to the image (its scriptlets skipped too) fails, naming it."""
        code, err, calls = self.upgrade_dnf(True)
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, ["-y upgrade --refresh -x qemu-guest-agent",
                                 "-y --setopt=tsflags=noscripts upgrade qemu-guest-agent"])
        code, err, calls = self.upgrade_dnf(False)
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, ["-y upgrade --refresh -x qemu-guest-agent"])
        code, err, calls = self.upgrade_dnf(True, pulls="liburing")
        self.assertEqual(code, 1)
        self.assertIn("the agent's upgrade also installed liburing, without its scriptlets", err)

    def test_cloud_init_done_is_any_answer_but_the_timeouts(self):
        """CLOUD_INIT_DONE under sh: cloud-init's wait answering at all (done, or with errors) is finished; timeout's
        124 (still running after 20 s) isn't; no cloud-init is nothing to wait for."""
        for rc, done in ((0, True), (1, True), (2, True), (124, False)):
            with self.subTest(rc=rc):
                d, env = self.fake_tools({"cloud-init": "exit 0", "timeout": f'echo "$*" > "{self.d}/t"; exit {rc}'})
                r = subprocess.run(["/bin/sh", "-c", pk.CLOUD_INIT_DONE], capture_output=True, text=True,
                                   timeout=30, env=env)
                self.assertEqual(r.returncode == 0, done, r.stderr)
                with open(os.path.join(self.d, "t"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), "20 cloud-init status --wait\n")
        d, env = self.fake_tools({"timeout": "exit 124"})
        r = subprocess.run(["/bin/sh", "-c", pk.CLOUD_INIT_DONE], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 0, "no cloud-init: finished")

    MID, PARENT_MID = "abc9ec8618214b018539d79a3f3cfbb5", "1a5f28aa79404928bb278ba8e6c59184"

    def old_kernels(self, installed, running, default=None, also_removes="", keeps=False, boot=None, entries=None,
                    entries_dir=True, rm_keeps=False):
        """OLD_KERNELS_DNF under bash with fake uname, grubby, rpm and dnf: <installed> is "name version-release.arch"
        lines (installonly: the kernel* ones), dnf's remove deletes its arguments from it (and <also_removes>, a
        package dnf takes along), or nothing with <keeps>. /boot is a directory of its own holding vmlinuz-<k> for each
        k in <boot> (default: the running kernel) and loader/entries/<name> for each <name>: <linux path> of <entries>
        (default: the build's own entry for the running kernel; None for a path: an entry with no linux line); no
        loader/entries at all without <entries_dir>; an rm that deletes nothing with <rm_keeps>.
        Returns (exit code, stderr, dnf's remove arguments or None, the packages left, the entries left)."""
        d = os.path.join(self.d, f"fake-{len(os.listdir(self.d))}")
        os.makedirs(d)
        bootdir = os.path.join(d, "boot")
        os.makedirs(os.path.join(bootdir, "loader", "entries") if entries_dir else bootdir)
        for k in boot if boot is not None else [running]:
            open(os.path.join(bootdir, f"vmlinuz-{k}"), "w").close()
        if entries is None:
            entries = {f"{self.MID}-{running}.conf": f"/vmlinuz-{running}"} if entries_dir else {}
        for name, linux in entries.items():
            with open(os.path.join(bootdir, "loader", "entries", name), "w", encoding="utf-8") as f:
                f.write(f"title AlmaLinux\nversion {name}\n" + (f"linux {linux}\n" if linux else "") +
                        "options root=UUID=x\n")
        db = os.path.join(d, "installed")
        with open(db, "w", encoding="utf-8") as f:
            f.write("".join(x + "\n" for x in installed))
        fakes = {
            "uname": f"echo {running}",
            "grubby": f"echo /boot/vmlinuz-{default or running}",
            # rpm -qa --qf: "NAME V-R.A" when the format has a space after NAME, else "NAME-V-R.A"
            "rpm": f'case "$3" in "%{{NAME}} "*) cat {db};; *) sed "s/ /-/" {db};; esac',
            "dnf": (f'case " $* " in\n'
                    f'  *" repoquery "*) awk \'$1 ~ /^kernel/ {{print $1 "-" $2, $2}}\' {db};;\n'
                    f'  *" remove "*) shift 4; echo "$*" > {d}/removed\n'
                    f'    {"" if not keeps else "exit 0"}\n'
                    f'    for p in "$@" {also_removes}; do grep -vxF "$(echo "$p" | sed -E "s/-([^-]+-[^-]+)$/ \\1/")"'
                    f' {db} > {db}.n || true; mv {db}.n {db}; done;;\n'
                    f'esac'),
        }
        if rm_keeps:
            fakes["rm"] = "exit 0"
        for name, body in fakes.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\n" + body + "\n")
            os.chmod(os.path.join(d, name), 0o755)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"])
        self.assertEqual(pk.OLD_KERNELS_DNF.count("\nboot=/boot\n"), 1)
        script = pk.OLD_KERNELS_DNF.replace("\nboot=/boot\n", f"\nboot={bootdir}\n")
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
        removed = None
        if os.path.exists(os.path.join(d, "removed")):
            with open(os.path.join(d, "removed"), encoding="utf-8") as f:
                removed = sorted(f.read().split())
        with open(db, encoding="utf-8") as f:
            return (r.returncode, r.stderr, removed, f.read().split("\n")[:-1],
                    sorted(os.listdir(os.path.join(bootdir, "loader", "entries"))) if entries_dir else None)

    OLD, NEW = "6.12.0-264.24.1.el10_3.x86_64", "6.12.0-264.27.1.el10_3.x86_64"

    def two_kernels(self):
        return [f"{p} {v}" for v in (self.OLD, self.NEW) for p in ("kernel", "kernel-core", "kernel-modules")] + \
            ["kmod-foo 1.2-3.el10.x86_64", "bash 5.2.26-6.el10.x86_64"]

    def test_old_kernels_removes_exactly_the_old_kernels_packages(self):
        code, err, removed, left, _ = self.old_kernels(self.two_kernels(), self.NEW)
        self.assertEqual(code, 0, err)
        self.assertEqual(removed, sorted(f"{p}-{self.OLD}" for p in ("kernel", "kernel-core", "kernel-modules")))
        self.assertIn("kmod-foo 1.2-3.el10.x86_64", left, "a kmod has its own version: kept")
        self.assertIn(f"kernel-core {self.NEW}", left)

    def test_old_kernels_with_one_kernel_removes_nothing(self):
        code, err, removed, left, _ = self.old_kernels([f"kernel-core {self.NEW}"], self.NEW)
        self.assertEqual((code, removed), (0, None), err)

    def test_old_kernels_refuses_when_the_default_isnt_the_running_kernel(self):
        code, err, removed, left, _ = self.old_kernels(self.two_kernels(), self.OLD, default=self.NEW)
        self.assertEqual((code, removed), (1, None))
        self.assertIn("but the image boots", err)

    def test_old_kernels_refuses_to_remove_a_newer_kernel(self):
        """The bootloader's default left on the parent's kernel (no UPDATEDEFAULT): the upgraded one isn't removed."""
        code, err, removed, left, _ = self.old_kernels(self.two_kernels(), self.OLD)
        self.assertEqual((code, removed), (1, None))
        self.assertIn("is installed and newer", err)

    def test_old_kernels_fails_when_the_removal_takes_another_package(self):
        code, err, removed, left, _ = self.old_kernels(self.two_kernels(), self.NEW,
                                                    also_removes="kmod-foo-1.2-3.el10.x86_64")
        self.assertEqual(code, 1)
        self.assertIn("the removal also took: kmod-foo-1.2-3.el10.x86_64", err)

    def test_old_kernels_fails_when_an_old_kernel_is_left(self):
        code, err, removed, left, _ = self.old_kernels(self.two_kernels(), self.NEW, keeps=True)
        self.assertEqual(code, 1)
        self.assertIn(f"kernels still installed: {self.OLD} {self.NEW}", err)

    def test_old_kernels_deletes_the_parents_entry_under_another_prefix(self):
        """The parent image's entry for its kernel, named for its machine-id, outlives the kernel's removal
        (issue 213)."""
        parent, own = f"{self.PARENT_MID}-{self.OLD}.conf", f"{self.MID}-{self.NEW}.conf"
        code, err, removed, left, entries = self.old_kernels(
            self.two_kernels(), self.NEW, entries={parent: f"/vmlinuz-{self.OLD}", own: f"/vmlinuz-{self.NEW}"})
        self.assertEqual(code, 0, err)
        self.assertEqual(entries, [own])

    def test_old_kernels_with_one_kernel_still_deletes_a_stale_entry(self):
        stale, own = f"{self.PARENT_MID}-{self.OLD}.conf", f"{self.MID}-{self.NEW}.conf"
        code, err, removed, left, entries = self.old_kernels(
            [f"kernel-core {self.NEW}"], self.NEW, entries={stale: f"/vmlinuz-{self.OLD}", own: f"/vmlinuz-{self.NEW}"})
        self.assertEqual((code, removed, entries), (0, None, [own]), err)

    def test_old_kernels_keeps_entries_whose_kernel_is_there(self):
        """/boot on the root file system (linux /boot/vmlinuz-<k>), an entry with no linux line, and another kernel's
        entry whose kernel is still in /boot: all kept."""
        names = {f"{self.MID}-{self.NEW}.conf": f"/boot/vmlinuz-{self.NEW}", "rescue.conf": f"/vmlinuz-{self.OLD}",
                 "efi.conf": None}
        code, err, removed, left, entries = self.old_kernels([f"kernel-core {self.NEW}"], self.NEW,
                                                             boot=[self.NEW, self.OLD], entries=names)
        self.assertEqual((code, entries), (0, sorted(names)), err)

    def test_old_kernels_fails_with_no_entry_for_the_running_kernel(self):
        code, err, removed, left, entries = self.old_kernels(
            self.two_kernels(), self.NEW, entries={f"{self.PARENT_MID}-{self.OLD}.conf": f"/vmlinuz-{self.OLD}"})
        self.assertEqual((code, entries), (1, []))
        self.assertIn(f"no boot loader entry for the running kernel {self.NEW}", err)

    def test_old_kernels_with_no_entries_directory_does_nothing_more(self):
        code, err, removed, left, entries = self.old_kernels(self.two_kernels(), self.NEW, entries_dir=False)
        self.assertEqual((code, entries), (0, None), err)
        self.assertEqual(removed, sorted(f"{p}-{self.OLD}" for p in ("kernel", "kernel-core", "kernel-modules")))

    def test_old_kernels_fails_when_a_stale_entry_is_left(self):
        stale, own = f"{self.PARENT_MID}-{self.OLD}.conf", f"{self.MID}-{self.NEW}.conf"
        code, err, removed, left, entries = self.old_kernels(
            self.two_kernels(), self.NEW, rm_keeps=True,
            entries={stale: f"/vmlinuz-{self.OLD}", own: f"/vmlinuz-{self.NEW}"})
        self.assertEqual(code, 1)
        self.assertIn(f"boot loader entries still name a missing kernel: {stale}", err)

    def test_old_kernels_fails_with_only_entries_without_a_linux_line(self):
        """EL's grub boots from BLS entries: an image left with none for its kernel wouldn't boot."""
        code, err, removed, left, entries = self.old_kernels([f"kernel-core {self.NEW}"], self.NEW,
                                                             entries={"efi.conf": None})
        self.assertEqual((code, entries), (1, ["efi.conf"]))
        self.assertIn(f"no boot loader entry for the running kernel {self.NEW}", err)

    def old_kernels_deb(self, installed, running, also_removes="", keeps=False, script=None):
        """OLD_KERNELS_DEB (or <script>) under bash with fake uname, dpkg-query and apt-get: <installed> is the
        installed packages' names, apt-get's purge deletes its arguments from them (and <also_removes>, a package it
        takes along), or nothing with <keeps>. Returns (exit code, stdout, stderr, the purge's arguments or None, the
        packages left)."""
        d = os.path.join(self.d, f"fake-{len(os.listdir(self.d))}")
        os.makedirs(d)
        db = os.path.join(d, "installed")
        with open(db, "w", encoding="utf-8") as f:
            f.write("".join(x + "\n" for x in installed))
        _, env = self.fake_tools({
            "uname": f"echo {running}",
            # -W -f='${db:Status-Abbrev} ${Package}\n' [pattern]: "ii  <name>" for each installed one the glob matches
            "dpkg-query": f'pat="${{3:-*}}"\nwhile read -r n; do case "$n" in $pat) echo "ii  $n";; esac; done < {db}',
            "apt-get": (f'shift 3; [ "$1" = purge ] || exit 2; shift; echo "$*" > {d}/purged\n'
                        f'{"exit 0" if keeps else ""}\n'
                        f'for p in "$@" {also_removes}; do grep -vxF "$p" {db} > {db}.n || true; mv {db}.n {db}; done'),
        }, system=True)
        r = subprocess.run(["/bin/bash", "-c", script or pk.OLD_KERNELS_DEB], capture_output=True, text=True,
                           timeout=30, env=env)
        purged = None
        if os.path.exists(os.path.join(d, "purged")):
            with open(os.path.join(d, "purged"), encoding="utf-8") as f:
                purged = sorted(f.read().split())
        with open(db, encoding="utf-8") as f:
            return r.returncode, r.stdout, r.stderr, purged, f.read().split("\n")[:-1]

    DEB_OLD, DEB_NEW = "6.12.111+deb13-cloud-amd64", "6.12.113+deb13-cloud-amd64"
    UBU_OLD, UBU_NEW = "6.8.0-89-generic", "6.8.0-100-generic"

    def debian_two(self):
        """Debian 13's cloud image after an upgrade that brought a kernel: the parent's and the new one, signed
        and the unsigned build beside one, the new one's debug image (not a kernel of its own), the metapackage and
        the rest."""
        return [f"linux-image-{self.DEB_OLD}", f"linux-image-{self.DEB_NEW}", f"linux-image-{self.DEB_OLD}-unsigned",
                f"linux-image-{self.DEB_NEW}-dbg", "linux-image-cloud-amd64", "linux-base", "linux-sysctl-defaults",
                "bash", "qemu-guest-agent"]

    def ubuntu_two(self):
        """Ubuntu 24.04's: each kernel's image, modules, extra modules and headers (flavoured and flavourless),
        with the metapackages; 6.8.0-100 sorts after 6.8.0-89 by version, not by text."""
        return [f"{p}-{r}" for r in (self.UBU_OLD, self.UBU_NEW) for p in
                ("linux-image", "linux-modules", "linux-modules-extra", "linux-headers")] + \
            ["linux-headers-6.8.0-89", "linux-headers-6.8.0-100", "linux-virtual", "linux-image-virtual",
             "linux-headers-virtual", "linux-headers-generic", "linux-base", "bash"]

    def test_old_kernels_deb_purges_exactly_debians_old_kernel(self):
        code, out, err, purged, left = self.old_kernels_deb(self.debian_two(), self.DEB_NEW)
        self.assertEqual(code, 0, err)
        self.assertEqual(purged, sorted([f"linux-image-{self.DEB_OLD}", f"linux-image-{self.DEB_OLD}-unsigned"]))
        for kept in (f"linux-image-{self.DEB_NEW}", "linux-image-cloud-amd64", "linux-base", "linux-sysctl-defaults"):
            self.assertIn(kept, left)
        self.assertIn(f"kernel {self.DEB_NEW} kept; purged", out)

    def test_old_kernels_deb_purges_ubuntus_old_kernel_with_its_modules_and_headers(self):
        code, out, err, purged, left = self.old_kernels_deb(self.ubuntu_two(), self.UBU_NEW)
        self.assertEqual(code, 0, err)
        self.assertEqual(purged, sorted([f"{p}-{self.UBU_OLD}" for p in
                                         ("linux-image", "linux-modules", "linux-modules-extra", "linux-headers")]
                                        + ["linux-headers-6.8.0-89"]))
        for kept in (f"linux-image-{self.UBU_NEW}", f"linux-modules-{self.UBU_NEW}", "linux-headers-6.8.0-100",
                     "linux-virtual", "linux-image-virtual", "linux-headers-virtual", "linux-headers-generic"):
            self.assertIn(kept, left)

    def test_old_kernels_deb_with_one_kernel_purges_nothing(self):
        code, out, err, purged, left = self.old_kernels_deb([f"linux-image-{self.DEB_NEW}", "bash"], self.DEB_NEW)
        self.assertEqual((code, purged), (0, None), err)
        self.assertIn("the only one", out)

    def test_old_kernels_deb_refuses_to_purge_a_newer_kernel(self):
        """Still on the parent's kernel (grub's default isn't the newest): nothing purged, the build fails."""
        code, out, err, purged, left = self.old_kernels_deb(self.ubuntu_two(), self.UBU_OLD)
        self.assertEqual((code, purged), (1, None))
        self.assertIn(f"the newest kernel installed is {self.UBU_NEW}", err)

    def test_old_kernels_deb_refuses_another_flavour_of_the_running_version(self):
        code, out, err, purged, left = self.old_kernels_deb(
            [f"linux-image-{self.UBU_NEW}", "linux-image-6.8.0-100-aws", "bash"], self.UBU_NEW)
        self.assertEqual((code, purged), (1, None))
        self.assertIn("another flavour", err)

    def test_old_kernels_deb_fails_when_the_purge_takes_another_package(self):
        code, out, err, purged, left = self.old_kernels_deb(self.debian_two(), self.DEB_NEW, also_removes="bash")
        self.assertEqual(code, 1)
        self.assertIn("the purge also took: bash", err)

    def test_old_kernels_deb_fails_when_an_old_kernel_is_left(self):
        code, out, err, purged, left = self.old_kernels_deb(self.debian_two(), self.DEB_NEW, keeps=True)
        self.assertEqual(code, 1)
        self.assertIn(f"kernels still installed: {self.DEB_OLD} {self.DEB_NEW}", err)

    def test_kernel_boots_deb_is_the_newest_kernel_installed(self):
        """KERNEL_BOOTS_DEB: 0 when the running kernel is the newest installed (by version: 6.8.0-100 after
        6.8.0-89), 10 when it isn't, 1 when no kernel package is there."""
        for installed, running, want in ((self.ubuntu_two(), self.UBU_NEW, 0), (self.ubuntu_two(), self.UBU_OLD, 10),
                                         (self.debian_two(), self.DEB_NEW, 0), (self.debian_two(), self.DEB_OLD, 10),
                                         (["bash"], self.DEB_NEW, 1)):
            with self.subTest(running=running, want=want):
                code, out, err, purged, left = self.old_kernels_deb(installed, running, script=pk.KERNEL_BOOTS_DEB)
                self.assertEqual(code, want, err)
                self.assertIsNone(purged)

    def upgrade_apt(self, existing=None, apt_fails=False, executable=True, stale=False):
        """UPGRADE under bash with fake cloud-init and apt-get, its policy-rc.d written to a temporary path rather
        than /usr/sbin: apt-get's full-upgrade asks the policy as deb-systemd-invoke and invoke-rc.d would.
        <existing>: an image's own policy-rc.d (a script body) there before, <executable> or not; <stale>: a
        policy-rc.d.pvebakery left there before. Returns (exit code, stderr, the
        answers, the policy-rc.d after, NEEDRESTART_SUSPEND as apt-get saw it)."""
        d = os.path.join(self.d, f"apt-{len(os.listdir(self.d))}")
        os.makedirs(d)
        pol = os.path.join(d, "policy-rc.d")
        if existing is not None:
            with open(pol, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + existing + "\n")
            os.chmod(pol, 0o755 if executable else 0o644)
        if stale:
            with open(pol + ".pvebakery", "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 0\n")
        asks = ("qemu-guest-agent.service restart", "--quiet qemu-guest-agent restart", "ssh.service restart",
                "cron restart")
        _, env = self.fake_tools({
            "cloud-init": "exit 0",
            "apt-get": (f'case "$*" in *full-upgrade*) echo "$NEEDRESTART_SUSPEND" > {d}/nr\n'
                        + "".join(f'"{pol}" {a}; echo "{a}: $?" >> {d}/asks\n' for a in asks)
                        + ("exit 100;; esac" if apt_fails else "esac")),
        }, system=True)
        script = pk.UPGRADE.replace("/usr/sbin/policy-rc.d", pol)
        self.assertNotEqual(script, pk.UPGRADE)
        r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
        if stale:
            self.assertFalse(os.path.exists(os.path.join(d, "asks")), "no upgrade")
            return r.returncode, r.stderr, None, None, None
        with open(os.path.join(d, "asks"), encoding="utf-8") as f:
            answers = f.read().splitlines()
        after = None
        if os.path.exists(pol):
            with open(pol, encoding="utf-8") as f:
                after = f.read()
        self.assertFalse(os.path.exists(pol + ".pvebakery"), "nothing left beside it")
        with open(os.path.join(d, "nr"), encoding="utf-8") as f:
            return r.returncode, r.stderr, answers, after, f.read().strip()

    def test_the_apt_upgrade_holds_the_agents_restart(self):
        """Debian's and Ubuntu's agent package restarts the agent on an upgrade, which would stop the upgrade running
        under it (https://github.com/sethkor/pvebakery/issues/115): for the upgrade, policy-rc.d answers 101 (don't)
        for the agent's unit and 0 for every other, needrestart's apt hook is off, and the policy-rc.d is gone
        afterwards, whether the upgrade passed or failed."""
        for fails in (False, True):
            with self.subTest(apt_fails=fails):
                code, err, answers, after, nr = self.upgrade_apt(apt_fails=fails)
                self.assertEqual(code, 100 if fails else 0, err)
                self.assertEqual(answers, ["qemu-guest-agent.service restart: 101",
                                           "--quiet qemu-guest-agent restart: 101",
                                           "ssh.service restart: 0", "cron restart: 0"])
                self.assertIsNone(after, "no policy-rc.d left in the image")
                self.assertEqual(nr, "1")

    def test_the_apt_upgrade_keeps_an_images_own_policy(self):
        """A policy-rc.d the image has is asked for every unit but the agent's, and put back afterwards."""
        own = 'case "$1" in ssh*) exit 101;; esac\nexit 0'
        code, err, answers, after, nr = self.upgrade_apt(existing=own)
        self.assertEqual(code, 0, err)
        self.assertEqual(answers, ["qemu-guest-agent.service restart: 101", "--quiet qemu-guest-agent restart: 101",
                                   "ssh.service restart: 101", "cron restart: 0"])
        self.assertEqual(after, "#!/bin/sh\n" + own + "\n")
        code, err, answers, after, nr = self.upgrade_apt(existing=own, executable=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(answers, ["qemu-guest-agent.service restart: 101", "--quiet qemu-guest-agent restart: 101",
                                   "ssh.service restart: 0", "cron restart: 0"], "not executable: not asked")
        self.assertEqual(after, "#!/bin/sh\n" + own + "\n")

    def test_the_apt_upgrade_refuses_a_policy_left_beside_the_images(self):
        """A policy-rc.d.pvebakery already there (an earlier step's, never put back): the upgrade refuses, changing
        nothing, rather than lose the image's own policy-rc.d."""
        code, err, *_ = self.upgrade_apt(existing="exit 0", stale=True)
        self.assertEqual(code, 1)
        self.assertIn("policy-rc.d.pvebakery is there already", err)

    def test_a_failed_kernel_check_fails_the_build(self):
        self.node(codes={"|| exit 10": 1})   # no kernel package, or uname failing: exit 1, not 10
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("failed at build (kernel check)", self.posts[-1][1])
        self.assertNotIn("old-kernels", self.build_steps())

    def test_a_failed_removal_of_the_old_kernels_fails_the_build(self):
        self.node(codes={"purge $pkgs": 1})
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("failed at build (old kernels)", self.posts[-1][1])

    def test_cve_scan_waits_for_first_boot_and_uses_the_parents_release(self):
        self.run_it()
        scan = [sc for n, sc in self.node()["scripts"] if "debsecan" in sc][0]
        self.assertIn("cloud-init status --wait", scan)
        self.assertIn("VERSION_CODENAME", scan)
        self.assertIn("--no-install-recommends", scan)

    def test_a_node_short_of_space_is_still_pruned(self):
        del self.tree["distribution"]["keep-two"]   # every-node's keep: 3 (keep-two would make it 2)
        self.run_it()   # publishes img-hello-1.0.0-1 on this node
        r = self.remote("node3")
        os.makedirs(r)
        for n in (1, 2, 3, 4):   # another recipe's old builds, filling node3
            with open(os.path.join(r, f"img-other-1.0.0-{n}.qcow2"), "w", encoding="utf-8") as f:
                f.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"}, avail={"node3": 2**30})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 1, out)
        self.assertEqual(sorted(os.listdir(r)), ["img-other-1.0.0-2.qcow2", "img-other-1.0.0-3.qcow2",
                                                 "img-other-1.0.0-4.qcow2"], "pruned even though the copy failed")
        self.assertTrue(any("GiB free" in x for x in out), out)

    def test_distribution_has_a_time_budget(self):
        self.run_it()
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        with mock.patch.object(pk, "DISTRIBUTE_BUDGET", -1):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 1)
        self.assertTrue(any("are used up" in x for x in out), out)

    def test_stopped_while_copying_still_reports(self):
        self.node(nodes={LOCAL: "online", "node3": "online"}, sigterm_copy=True)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, "built and published")
        self.assertFalse(self.posts[-2][0], "the build's notice")
        self.assertTrue(self.posts[-1][0])
        self.assertIn("not copied to every node", self.posts[-1][1])

    def test_a_unit_job_whose_tree_fails_its_checks_says_so_in_slack(self):
        # A build of one pipeline, a refresh (what a unit starts) or the runner's daily run or summary: a bad tree
        # mustn't end on stderr only
        bad = os.path.join(self.d, "bad-tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(bad, d))
        with open(os.path.join(bad, "pipelines", "hello.yml"), "a", encoding="utf-8") as f:
            f.write("nonsense: 1\n")
        for argv, what in ((["run", "hello"], "image pipeline hello"), (["refresh"], "guest refresh")):
            self.posts.clear()
            with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pk.main(["--root", bad, *argv]), 1)
            self.assertEqual(len(self.posts), 1, argv)
            alert, text = self.posts[0]
            self.assertTrue(alert)
            self.assertIn(f":x: {what} not started on {LOCAL}", text)
            self.assertIn("doesn't pass its checks", text)
        for argv in (["run", "--dry-run"], ["run", "--due"], ["check"]):   # not a unit's job: stderr only
            self.posts.clear()
            with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pk.main(["--root", bad, *argv]), 1)
            self.assertEqual(self.posts, [], argv)
        for cmd, what in (("daily", "daily run"), ("summary", "weekly summary")):   # the runner's timers: an alert
            self.posts.clear()
            with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pk.main(["--root", bad, cmd]), 1)
            self.assertEqual(len(self.posts), 1, cmd)
            alert, text = self.posts[0]
            self.assertTrue(alert)
            self.assertIn(f":x: image pipeline's {what} on {LOCAL} didn't run: the tree doesn't pass its checks", text)
        self.patch("RUNNER_NODE", "node3")   # another node's timer: quiet, exit 0, as with a good tree
        for cmd in ("daily", "summary"):
            self.posts.clear()
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", err):
                self.assertEqual(pk.main(["--root", bad, cmd]), 0, "no failed unit on a node with nothing to do")
            self.assertEqual(self.posts, [], cmd)
            self.assertIn("hello.yml", err.getvalue(), "the journal still names the problem")
            self.assertIn(f"not running {cmd} here", err.getvalue())
        with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(pk.main(["--root", bad, "check"]), 1, "anything but the timers still fails there")

    def test_a_unit_job_whose_tree_cant_be_read_says_so_in_slack(self):
        """A dangling symlink in the tree, or a directory of it that can't be listed: the same alert as any other bad
        tree, naming what can't be read, not a traceback that only the journal has."""
        bad = os.path.join(self.d, "unreadable-tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(bad, d))
        jobs = (["daily"], ["summary"], ["refresh"], ["run", "hello"])

        def alerts(argv, why):
            self.posts.clear()
            with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pk.main(["--root", bad, *argv]), 1)
            self.assertEqual(len(self.posts), 1, argv)
            alert, text = self.posts[0]
            self.assertTrue(alert)
            self.assertIn(f"the tree doesn't pass its checks ({why}", text)

        def refused(path):   # the tree's first directory: check_all has no document to name
            if path == os.path.join(bad, "components"):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            return listdir(path)
        listdir = os.listdir
        for argv in jobs:
            with self.subTest(argv=argv), mock.patch.object(os, "listdir", refused):
                alerts(argv, "components: can't be read: Permission denied)")
        os.remove(os.path.join(bad, "distribution", "every-node.yml"))
        os.symlink("/nonexistent/x.yml", os.path.join(bad, "distribution", "every-node.yml"))
        for argv in jobs:
            with self.subTest(argv=argv):
                alerts(argv, "distribution/every-node.yml: can't be read: No such file or directory")

    def test_run_honours_state(self):
        other = os.path.join(self.d, "other-state.json")
        with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(pk, "check_all", lambda root: self.tree):
            rc = pk.main(["run", "hello", "--state", other])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(other))
        self.assertFalse(os.path.exists(pk.STATE))

    def test_a_pipeline_with_component_files_tests_them_with_its_test_secret(self):
        """The fixture's hello-files pipeline (the recipe of the hello-dispatcher and hello-pool guests): its second
        component's files reach the test instance too, the test secret goes in on stdin and never into a script,
        and the manifest records the sha256 of each file that went in."""
        self.tree["pipelines"]["hello-files"] = {**bakery.tree()["pipelines"]["hello-files"], "enabled": True}
        self.tree["pipelines"]["hello-files"]["testSecrets"] = [SECRET]
        priv = os.path.join(self.d, "priv")
        os.makedirs(priv)
        with open(os.path.join(priv, SECRET), "w", encoding="utf-8") as f:
            f.write(SECRET_TEXT)
        self.patch("SECRETS_DIR", priv)
        rc, out = self.run_it("hello-files")
        self.assertEqual(rc, 0, out)
        test = "\n".join(self.scripts("test"))
        cd = pk.COMPONENT_DIR
        self.assertIn(f"mv '{cd}/.hello-files.upload/new' '{cd}/hello-files'", test, "the component's files")
        self.assertIn("\n/usr/local/bin/hello-check\n", test)
        self.assertEqual(self.node()["files"], {f"/run/pvebakery/secrets/{SECRET}": SECRET_TEXT})
        build = "\n".join(self.scripts("build"))
        self.assertIn(f"install -m 0644 -o 'root' {cd}/hello-files/hello.conf /etc/hello.conf", build,
                      "the recipe's parameter filled in")
        self.assertNotIn("NOT-A-REAL-VALUE", build + test, "the secret never in a script")
        with open(os.path.join(pk.LIB, "images", "hello-files", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        files = m["components"][1]["files"]
        self.assertEqual(sorted(files), ["bin/hello-check", "hello.conf"])
        with open(os.path.join(bakery.TREE, "components", "hello-files", "1.0.0", "hello.conf"), "rb") as f:
            self.assertEqual(files["hello.conf"], hashlib.sha256(f.read()).hexdigest(), "the bytes that went in")

    def test_a_new_runner_release_builds_with_its_version_and_hash(self):
        """A new release makes the runner pipeline due, and the build puts the release's version and its digest into
        the steps, where the tarball is checked against it."""
        sha = "cd" * 32
        self.runner_tree("2.339.0", sha)
        state = {RUNNER: {"recipe": self.tree["pipelines"][RUNNER]["recipe"], "built": "2026-10-15T00:00:00Z",
                          "sources": {"debian-13-genericcloud": VM_PARENT["version"],
                                      "github-runner": SOURCES["github-runner"]["version"]}}}
        srcs = {**SOURCES, "github-runner": {"version": "2.339.0", "sha256": sha}}
        (n, decision, reasons), = pk.plan(self.tree, state, srcs, NOW, only=(RUNNER,))
        self.assertEqual(decision, "build", reasons)
        self.assertIn("github-runner 2.330.0 → 2.339.0", reasons)
        rc, out = self.run_it(RUNNER)
        self.assertEqual(rc, 0, out)
        build = "\n".join(self.scripts("build"))
        self.assertIn("/releases/download/v2.339.0/actions-runner-linux-x64-2.339.0.tar.gz", build)
        self.assertIn(f"echo '{sha}  '\"$tarball\" | sha256sum -c -", build)
        rv = self.tree["pipelines"][RUNNER]["recipe"].split("/")[1]
        with open(os.path.join(pk.LIB, "images", RUNNER, f"{rv}-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["resolved"]["github-runner"], "2.339.0")
        summary = pk.summary(self.tree, NOW)
        self.assertRegex(summary, rf"{RUNNER}: img-{RUNNER}-{rv}-1, .*, github-runner 2\.339\.0\n",
                         "the summary names each resolved source but the parent")
        self.assertNotIn("debian-13-genericcloud 2", summary)
        self.assertEqual({k: m["components"][0]["parameters"][k] for k in ("version", "sha256")},
                         {"version": "2.339.0", "sha256": sha}, "the manifest records the hash it checked")

    def test_a_release_that_cant_be_resolved_fails_the_build_at_setup(self):
        """No digest (or the API down) is the source failing, as any source does: no instance."""
        self.runner_tree()

        def resolve(s):
            if s == "github-runner":
                raise ValueError("release v2.339.0's actions-runner-linux-x64-2.339.0.tar.gz has no sha256 digest")
            return self.parent
        self.patch("resolve", resolve)
        rc, out = self.run_it(RUNNER)
        self.assertEqual(rc, 1, out)
        self.assertTrue(any(alert and "failed at setup (github-runner)" in text and "no sha256 digest" in text
                            for alert, text in self.posts), self.posts)
        self.assertNotIn("failed", self.state().get(RUNNER, {}), "unreachable is transient: not recorded")
        self.assertNotIn("qm create", self.calls(), "no instance without a checked hash")

    def test_a_rollback_to_a_pinned_recipe_still_fails_on_a_new_release(self):
        """Recipe versions are never edited, so an older one that pins the runner's release keeps its pin. A
        pipeline rolled back to it fails at setup on a newer release before anything is made (recorded, so it isn't
        retried at every run), and the next release tries again."""
        self.runner_tree("2.339.0")
        old = copy.deepcopy(self.tree["recipes"][RUNNER]["1.0.0"])
        old["version"] = "0.9.0"
        old["components"][0]["parameters"].update(version={"resolve": "github-runner", "pin": "2.330.0"},
                                                  sha256=RUNNER_SHA)
        self.tree["recipes"][RUNNER]["0.9.0"] = old
        self.tree["pipelines"][RUNNER]["recipe"] = f"{RUNNER}/0.9.0"
        rc, out = self.run_it(RUNNER)
        self.assertEqual(rc, 1, out)
        state = self.state()
        self.assertEqual(state[RUNNER]["failed"]["stage"], "setup github-runner")
        self.assertEqual(state[RUNNER]["failed"]["sources"]["github-runner"], "2.339.0")
        self.assertTrue(any(alert and f"github-runner 2.339.0 is out, recipe {RUNNER}/0.9.0 pins 2.330.0" in text
                            for alert, text in self.posts), self.posts)
        self.assertNotIn("qm create", self.calls(), "no instance for a stale pin")
        srcs = {**SOURCES, "github-runner": {"version": "2.339.0", "sha256": "cd" * 32}}
        self.assertEqual(dict((n, d) for n, d, _ in pk.plan(self.tree, state, srcs, NOW))[RUNNER], "failed")
        srcs["github-runner"] = {"version": "2.340.0", "sha256": "ef" * 32}
        self.assertEqual(dict((n, d) for n, d, _ in pk.plan(self.tree, state, srcs, NOW))[RUNNER], "build",
                         "a newer release is a new input")
        self.assertEqual(pk.component_params(self.tree, old["components"][0],
                                             {"github-runner": {"version": "2.339.0"}})["version"], "2.330.0")

    def test_the_runner_builds_with_its_tarball_checked(self):
        self.runner_tree()
        rc, out = self.run_it(RUNNER)
        self.assertEqual(rc, 0, out)
        build = "\n".join(self.scripts("build"))
        test = "\n".join(self.scripts("test"))
        self.assertIn(f"echo '{RUNNER_SHA}  '\"$tarball\" | sha256sum -c -", build)
        self.assertIn("apt-get -o DPkg::Lock::Timeout=600 install -y -q --no-install-recommends ca-certificates curl "
                      "build-essential git jq unzip zstd\n", build,
                      "the recipe's packages, not the component's default")
        self.assertIn("\ntest ! -e /opt/actions-runner/.runner", build, "validate: never registered in the image")
        self.assertIn("Runner.Listener --version)\" = '2.330.0'", test, "the version resolved, in the test phase")

    def test_a_failing_runner_test_publishes_nothing(self):
        self.runner_tree()
        self.node(fail=["test|Runner.Listener --version"])
        rc, out = self.run_it(RUNNER)
        self.assertEqual(rc, 1, out)
        self.assertEqual([f for f in os.listdir(pk.IMPORT_DIR) if f.startswith("img-")], [], "no image")
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "images", RUNNER)), "no manifest")
        self.assertEqual(self.state()[RUNNER]["failed"]["stage"], f"test {RUNNER} Version")
        self.assertTrue(any(alert and RUNNER in text for alert, text in self.posts), self.posts)

    # ---- the daily run and the summary
    def test_daily_starts_what_is_due_and_nothing_else(self):
        started, out = self.daily()
        self.assertEqual(started, ["hello"])
        self.assertEqual(self.node()["started"][0], "pvebakery@hello.service")
        self.run_it()
        self.node(started=[])
        started, _ = self.daily()
        self.assertEqual(started, [], "built and up to date")
        self.assertEqual(self.node()["started"], ["pvebakery-refresh.service"], "then only the refresh")

    def test_daily_starts_the_refresh_even_when_it_starts_builds(self):
        started, _ = self.daily()
        self.assertEqual(started, ["hello"])
        self.assertEqual(self.node()["started"], ["pvebakery@hello.service", "pvebakery-refresh.service"],
                         "a build refreshes only its own recipe's guests: the others need the refresh too")

    def test_an_unreachable_source_warns_after_two_days_once_a_day(self):
        def down(s):
            raise OSError("timed out")
        self.daily()   # reached today
        self.patch("resolve", down)
        self.daily(NOW + datetime.timedelta(days=1))
        self.assertFalse([t for a, t in self.posts if "unreachable" in t], "one day: no warning yet")
        self.daily(NOW + datetime.timedelta(days=2))
        self.daily(NOW + datetime.timedelta(days=2, hours=3))
        warns = [t for a, t in self.posts if "unreachable" in t]
        self.assertEqual(len(warns), 1, "once a day")
        self.assertIn("debian-13-genericcloud unreachable since 2026-10-16T02:00Z", warns[0])   # NOW in UTC

    def test_an_unverified_parent_warns_at_once_and_an_unreachable_one_waits(self):
        """A checksum file whose signature doesn't verify may be tampering: "unverified", on its first failure, not
        after warn.source_down_days as for an unreachable source; once a day, and reset when it verifies again."""
        def unverified(s):
            raise pk.Unverified(f"parent {s}: SHA256SUMS.gpg doesn't verify SHA256SUMS (sqv exit 1: bad)")

        def down(s):
            raise OSError("timed out")
        self.daily()   # reached today
        self.patch("resolve", down)
        self.daily(NOW + datetime.timedelta(hours=1))
        self.assertFalse([t for a, t in self.posts if "debian-13-genericcloud" in t], "unreachable: no warning yet")
        self.patch("resolve", unverified)
        self.daily(NOW + datetime.timedelta(hours=2))
        self.daily(NOW + datetime.timedelta(hours=3))
        warns = [t for a, t in self.posts if a and "debian-13-genericcloud unverified" in t]
        self.assertEqual(len(warns), 1, f"at once, once a day: {self.posts}")
        self.assertIn("doesn't verify by the pinned key (Unverified: parent debian-13-genericcloud: SHA256SUMS.gpg",
                      warns[0])
        self.assertIn("The cause may be this node's (sqv missing or timing out, a bad shipped keyring", warns[0],
                      "names a local cause as well as the upstream")
        self.assertFalse([t for a, t in self.posts if "unreachable" in t], "never called unreachable")
        self.patch("resolve", lambda s: self.parent)
        self.daily(NOW + datetime.timedelta(hours=4))
        self.assertNotIn("unverified:debian-13-genericcloud", pk.load_json(pk.daily_path()).get("alerted", {}),
                         "verified again: reset")

    def test_two_days_down_allows_for_the_timers_jitter(self):
        def down(s):
            raise OSError("timed out")
        seen = datetime.datetime(2026, 10, 16, 3, 4)   # the 03:00 run, late in its RandomizedDelaySec
        self.daily(seen)
        self.patch("resolve", down)
        self.daily(datetime.datetime(2026, 10, 18, 2, 15))   # 1 d 23 h 11 min later: the second day's first run
        self.assertTrue([t for a, t in self.posts if "unreachable since 2026-10-15T17:04Z" in t])
        self.assertTrue(pk.down_long_enough(None, seen), "never reached")
        late = datetime.datetime(2026, 10, 16, 23, 55)   # a boot's catch-up run late in the day
        self.assertFalse(pk.down_long_enough("2026-10-16T23:55", late + datetime.timedelta(hours=26)),
                         "two calendar days on, but not two days: no warning yet")

    def test_a_failing_summary_alerts_and_exits_1(self):
        def broken(tree, now):
            raise KeyError("created")
        self.patch("summary", broken)
        self.patch("check_all", lambda root: self.tree)
        self.patch("not_runner", lambda cmd: False)
        self.patch("storage_ready", lambda: None)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", err):
            rc = pk.main(["summary"])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("KeyError"), 1, "said once in the journal")
        self.assertTrue(self.posts[-1][0] and "weekly summary failed: KeyError" in self.posts[-1][1])

    def test_a_summary_that_cant_run_alerts_as_the_daily_run_does(self):
        self.patch("check_all", lambda root: self.tree)
        self.patch("not_runner", lambda cmd: False)
        self.patch("storage_ready", lambda: "storage not mounted")
        with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(pk.main(["summary"]), 1)
        self.assertEqual(self.posts, [(True, f":x: image pipeline's weekly summary on {LOCAL} didn't run: "
                                             "storage not mounted")])

    def test_an_image_older_than_35_days_warns(self):
        self.run_it()
        self.daily(NOW + datetime.timedelta(days=36))
        self.assertTrue(any("is 36 days old" in t for a, t in self.posts))

    def test_summary_lists_images_and_guests(self):
        self.run_it()
        text = pk.summary(self.tree, NOW + datetime.timedelta(days=3))
        self.assertIn("hello: img-hello-1.0.0-1, 3 d old, 2 CVEs with a fix (1 high)", text)
        self.assertIn("guest hello: not created (disabled)", text)
        self.assertFalse(self.posts[-1][0], "a notice, not an alert")

    def test_refresh_window(self):
        self.assertTrue(pk.in_window("03:00-04:00", datetime.datetime(2026, 10, 17, 3, 30)))
        self.assertFalse(pk.in_window("03:00-04:00", datetime.datetime(2026, 10, 17, 4, 0)))
        self.assertTrue(pk.in_window("23:00-01:00", datetime.datetime(2026, 10, 17, 0, 30)))
        self.assertFalse(pk.in_window("23:00-01:00", datetime.datetime(2026, 10, 17, 12, 0)))

    # ---- baselines
    def test_the_baseline_is_recorded_and_reaches_every_node(self):
        self.node(nodes={LOCAL: "online", "node3": "online"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual((m["baseline"]["file"], m["baseline"]["files"]), ("img-hello-1.0.0-1.files.gz", 2))
        local = os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")
        remote = os.path.join(self.d, "nodes", "node3", "lib", "baselines", "img-hello-1.0.0-1.files.gz")
        with open(local, "rb") as a, open(remote, "rb") as b:
            data = a.read()
            self.assertEqual(data, b.read())
        self.assertEqual(hashlib.sha256(data).hexdigest(), m["baseline"]["sha256"])

    def test_the_baseline_v3_holds_metadata_and_its_skips(self):
        self.assertEqual(self.run_it()[0], 0)
        with open(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"), "rb") as f:
            data = gzip.decompress(f.read())
        head, _, meta = data.partition(b"\n# meta\n")
        self.assertTrue(head.startswith(b"# pvebakery baseline v3\n# paths: /usr /etc /boot /opt\n# skip: "), head)
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)["baseline"]
        self.assertEqual(m["format"], 3, "the manifest says the header's format: v3, with no skip-shm rules")
        self.assertEqual(m["skipShm"], [], "a Debian VM's: no SQLite shared-memory rule")
        self.assertIn(b"\n# meta-skip: /boot/efi\n", head)
        self.assertNotIn(b"# skip-shm:", head, "v4's line only with rules: a v3 baseline is as before")
        self.assertIn(b"aaaa  /usr/bin/bash", head)
        records = pk.meta_records(meta)
        self.assertIn(("l 777 0 0", b"/etc/x.service", b"/var/x"), records, "a symlink and its target")
        self.assertIn(("d 755 0 0", b"/etc/cloud/cloud.cfg.d", b""), records, "cloud.cfg.d is audited")
        self.assertNotIn(b"/etc/ssh/ssh_host_rsa_key", meta, "a host key is skipped")

    def test_a_recipes_baseline_skip_is_left_out_and_recorded(self):
        """A recipe's baselineSkip patterns follow the built-in skips: the files they match aren't in the baseline,
        and the baseline and the manifest record them, so an audit skips exactly those."""
        c = pk.GUEST_CONFIG_DIR
        self.tree["recipes"]["hello"]["1.0.0"]["baselineSkip"] = [f"{c}/app/*"]
        self.node(baseline_meta=f"f 755 0 0\0/usr/bin/bash\0\0d 755 0 0\0{c}/app\0\0f 644 0 0\0{c}/app/state.json\0\0"
                                f"f 644 0 0\0{c}/app/sub/x\0\0")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"), "rb") as f:
            head, _, meta = gzip.decompress(f.read()).partition(b"\n# meta\n")
        skip = next(x for x in head.split(b"\n") if x.startswith(b"# skip: "))
        self.assertTrue(skip.endswith(f" /etc/shadow- {c}/app/*".encode()), skip)
        records = pk.meta_records(meta)
        self.assertNotIn(f"{c}/app/state.json".encode(), meta, "the recipe's pattern is skipped")
        self.assertIn(("f 644 0 0", f"{c}/app/sub/x".encode(), b""), records, "one level below the pattern is audited")
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            self.assertEqual(f"{c}/app/*", json.load(f)["baseline"]["skip"][-1])

    def test_a_wildcard_directory_skip_leaves_a_hooks_tree_out_but_never_its_code(self):
        """`<config_dir>/app/*/*` leaves out what a launch hook writes two levels down, whatever the directory's name,
        but a file under a directory named like code stays in the baseline, so an audit still sees it."""
        c = pk.GUEST_CONFIG_DIR
        self.tree["recipes"]["hello"]["1.0.0"]["baselineSkip"] = [f"{c}/app/*/*"]
        self.node(baseline_meta=f"f 644 0 0\0{c}/app/keys/repo1\0\0f 644 0 0\0{c}/app/new-dir/x\0\0"
                                f"f 644 0 0\0{c}/app/lib/mod.py\0\0f 644 0 0\0{c}/app/a/b\0\0")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"), "rb") as f:
            _, _, meta = gzip.decompress(f.read()).partition(b"\n# meta\n")
        records = pk.meta_records(meta)
        self.assertNotIn(f"{c}/app/keys/repo1".encode(), meta)
        self.assertNotIn(f"{c}/app/new-dir/x".encode(), meta, "a directory the hook adds later is skipped too")
        self.assertNotIn(f"{c}/app/a/b".encode(), meta)
        self.assertIn(("f 644 0 0", f"{c}/app/lib/mod.py".encode(), b""), records, "code under lib/ stays audited")

    def test_a_baseline_stays_while_a_guest_runs_its_image(self):
        self.run_it()
        f = os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")
        manifests = pk.newest_manifests(self.tree)
        pk.sync_baselines(LOCAL, LOCAL, {}, print, None, manifests)
        self.assertTrue(os.path.exists(f), "the guests couldn't be listed: nothing deleted")
        pk.sync_baselines(LOCAL, LOCAL, {}, print, {"img-hello-1.0.0-1"}, manifests)
        self.assertTrue(os.path.exists(f), "out of the lifecycle's newest, but a guest still runs it")
        pk.sync_baselines(LOCAL, LOCAL, {}, print, set(), manifests)
        self.assertFalse(os.path.exists(f), "no guest runs it and the lifecycle dropped it")

    def test_skips_match_one_directory_level(self):
        m = pk.match_skip
        self.assertTrue(m("/etc/ssh/ssh_host_rsa_key", ["/etc/ssh/ssh_host_*"]))
        self.assertFalse(m("/etc/cloud/cloud.cfg.d/99-x.cfg", ["/etc/cloud/*"]), "* never matches /")
        self.assertTrue(m("/etc/cloud/cloud.cfg", ["/etc/cloud/*"]))
        self.assertFalse(m("/etc/ssh/ssh_host_x/y", ["/etc/ssh/ssh_host_*"]))
        self.assertFalse(m("/etc/hostsX", ["/etc/hosts"]))
        self.assertTrue(m("/etc/a.b", ["/etc/a?b"]))
        self.assertFalse(m("/etc/a/b", ["/etc/a?b"]))
        self.assertFalse(m("/etc/x\n/etc/hosts", ["/etc/hosts"]), "a name with a newline is matched whole")
        for p in pk.BASELINE_SKIP + pk.BASELINE_SKIP_LXC + sum(pk.BASELINE_SKIP_LXC_NET.values(), ()):
            self.assertFalse(m("/etc/cloud/cloud.cfg.d/99-bootcmd.cfg", [p]), p)

    def test_a_wildcard_directory_matches_one_level_and_never_code(self):
        """A wildcard in a directory's name stands for exactly one level (`*` never matches `/`), and no pattern
        skips a path any of whose directories is named like a directory of code, whatever a wildcard matched."""
        m = pk.match_skip
        pat = ["/etc/x/app/*/*"]
        self.assertTrue(m("/etc/x/app/keys/id.pub", pat))
        self.assertTrue(m("/etc/x/app/state/.cache", pat))
        self.assertTrue(m("/etc/x/app/library/x.py", pat), "only whole directory names count as code")
        self.assertFalse(m("/etc/x/app/top.json", pat), "one level too few")
        self.assertFalse(m("/etc/x/app/a/b/c.py", pat), "one level too many: not a tree")
        self.assertTrue(m("/etc/x/app/a/b/c.py", ["/etc/x/app/*/*/*"]))
        self.assertTrue(m("/etc/x/app/ab/f", ["/etc/x/app/a?/f"]))
        self.assertFalse(m("/etc/x/app/a/b/f", ["/etc/x/app/a?b/f"]), "? never matches /")
        for code in ("bin", "sbin", "lib", "lib32", "lib64", "libx32", "libexec", "LIB", "Bin", "LibExec"):
            self.assertFalse(m(f"/etc/x/app/{code}/mod.py", pat), code)
            self.assertFalse(m(f"/etc/x/app/a/{code}/mod.py", ["/etc/x/app/*/*/*"]), code)
            self.assertFalse(m(f"/etc/x/{code}/a/mod.py", ["/etc/x/*/*/*"]), code)
            self.assertFalse(m(f"/etc/x/app/{code}/mod.py", ["/etc/x/app/l*/*", "/etc/x/app/*/mod.py"]), code)
            self.assertFalse(m(f"/etc/x/app/{code}/mod.py", [f"/etc/x/app/{code}/*"]), "not even named literally")
            self.assertFalse(m(f"/etc/x/app/{code}", ["/etc/x/app/*"]), "nor its own entry: it could be a symlink")
        self.assertTrue(m("/etc/x/app/bins", ["/etc/x/app/*"]), "only whole names count")
        c, builtin = pk.GUEST_CONFIG_DIR, pk.BASELINE_SKIP
        self.assertTrue(m(f"{c}/role", builtin) and m(f"{c}/secrets/token", builtin))
        for entry in (f"{c}/lib", f"{c}/secrets/lib", f"{c}/Bin", f"{c}/secrets/libexec"):
            self.assertFalse(m(entry, builtin), f"the built-in skips don't reach {entry} either (check refuses it)")

    def test_a_metadata_record_that_doesnt_parse_fails_the_build(self):
        self.node(baseline_meta="f 7x5 0 0\0/usr/bin/bash\0\0")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("didn't arrive whole", self.posts[-1][1])

    def test_a_cut_short_size_and_sha256_line_fails_the_build(self):
        """The baseline script's own answer is only its output's size and sha256: cut short, nothing is read."""
        self.node(err="", fail=[])
        real = pk.Instance.exec

        def cut(inst, script, timeout, step="exec"):
            code, out, err = real(inst, script, timeout, step)
            return (code, out[: len(out) // 2], err) if "sha256sum | gzip" in script else (code, out, err)
        self.patch("Instance", type("I", (pk.Instance,), {"exec": cut}))
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("didn't arrive whole (no size and sha256", self.posts[-1][1])
        self.assertNotIn("reads_large", self.node())

    def test_a_baseline_over_the_output_limit_fails_the_build(self):
        self.patch("OUTPUT_MAX", 50)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertRegex(self.posts[-1][1], r"didn't arrive whole \([0-9]+ bytes of output, over 50\)")
        st = self.node()
        self.assertNotIn("reads_large", st, "nothing read")
        self.assertEqual(st["large_files"], {}, "removed all the same")

    def test_a_baseline_bigger_than_one_read_arrives_whole(self):
        """The baseline goes through a file in the instance's /run, read back AGENT_OUTPUT_CHUNK bytes per call (one
        exec-status answer of a few MB times out), each read starting where the last ended; then the file goes."""
        self.patch("AGENT_OUTPUT_CHUNK", 100)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        reads = st["reads_large"]
        self.assertGreater(len(reads), 2, "the stub's baseline is a few hundred bytes")
        self.assertEqual([r[1] for r in reads], [1 + 100 * i for i in range(len(reads))])
        self.assertEqual({r[2] for r in reads[:-1]}, {100})
        path = reads[0][0]
        self.assertRegex(path, r"^/run/pvebakery-out-[0-9a-f]{16}$", "a tmpfs, never in the image")
        self.assertEqual({r[0] for r in reads}, {path})
        self.assertEqual((st["large_files"], st["large_removed"]), ({}, [path]), "removed after the reads")
        producer = next(sc for sc in self.scripts("build") if "sha256sum | gzip -9 | base64" in sc)
        self.assertIn("umask 077", producer)
        self.assertIn('( set -C; : > "$o" ) || { echo "exec_large: $o is already there" >&2; rm -f "$s"; exit 97; }\n'
                      'bash "$s" >> "$o"', producer, "a new file, never a regular file already there")
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["baseline"]["files"], 2)

    def bad_read(self, fault):
        """A baseline read with <fault> (the stub's read_fault) fails the build: never a partial baseline. The file
        in the instance is removed all the same."""
        self.patch("AGENT_OUTPUT_CHUNK", 100)
        self.node(read_fault=fault)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("didn't arrive whole", self.posts[-1][1])
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")))
        return self.node()

    def test_a_baseline_read_a_byte_short_fails_the_build(self):
        st = self.bad_read({"cut": 1})
        self.assertEqual(len(st["reads_large"]), 2, "stopped at the short read")
        self.assertEqual(st["large_files"], {}, "removed after a bad read too")

    def test_a_baseline_read_with_a_byte_changed_fails_the_build(self):
        st = self.bad_read({"flip": 1})   # the read's length is right: the whole output's sha256 catches it
        self.assertGreater(len(st["reads_large"]), 2, "read to the end, then refused")
        self.assertEqual(st["large_files"], {}, "removed after a bad read too")

    def test_a_baseline_read_that_fails_fails_the_build(self):
        st = self.bad_read({"fail": 1})
        self.assertIn("the read at byte 100 exited 1", self.posts[-1][1])
        self.assertEqual((len(st["reads_large"]), st["large_files"]), (2, {}), "stopped there, the file removed")

    def test_a_baseline_read_that_isnt_base64_fails_the_build(self):
        st = self.bad_read({"garbage": 1})
        self.assertIn("the read at byte 100 isn't base64", self.posts[-1][1])
        self.assertEqual((len(st["reads_large"]), st["large_files"]), (2, {}), "stopped there, the file removed")

    def flaky_second_read(self, fails):
        """Instance.exec raising an AgentError (qga's "got timeout") on the first <fails> tries of the baseline's
        second read; returns the timeout of each try."""
        self.patch("AGENT_OUTPUT_CHUNK", 100)
        real, tries = pk.Instance.exec, []

        def exec(inst, script, timeout, step="exec"):
            if script.startswith("tail -c +101 "):
                tries.append(timeout)
                if len(tries) <= fails:
                    raise pk.AgentError(255, ["qm", "guest", "exec-status"], "", "agent: got timeout")
            return real(inst, script, timeout, step)
        self.patch("Instance", type("I", (pk.Instance,), {"exec": exec}))
        return tries

    def test_a_baseline_read_that_hits_an_agent_error_is_tried_again(self):
        tries = self.flaky_second_read(pk.READ_RETRIES)   # the reads are idempotent
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(tries), pk.READ_RETRIES + 1)
        self.assertIn("the read at byte 100 failed (agent: got timeout): trying it again", out)
        self.assertEqual(self.node()["large_files"], {})

    def test_a_baseline_read_whose_agent_errors_outlast_the_retries_fails_the_build(self):
        tries = self.flaky_second_read(99)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(tries), pk.READ_RETRIES + 1, "tried, then given up")
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")))
        self.assertEqual(self.node()["large_files"], {}, "removed after the agent error too")

    def test_baseline_reads_past_their_deadline_fail_the_build(self):
        self.patch("AGENT_OUTPUT_CHUNK", 100)
        self.patch("READ_DEADLINE", 0)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("didn't arrive whole (the reads took over 0 s (stopped at byte 0))", self.posts[-1][1])
        st = self.node()
        self.assertNotIn("reads_large", st)
        self.assertEqual(st["large_files"], {}, "removed all the same")

    def large_guest(self, payload, clock, tick=0, on_remove=None):
        """An Instance whose exec answers exec_large's script with <payload>'s size and sha256, each read with its
        bytes (base64, one byte per read), and the removal by raising <on_remove> if given; each exec moves <clock>
        (a one-item list) on by <tick> seconds. Returns it and the list of each exec's (script, timeout)."""
        calls = []

        def exec(inst, script, timeout, step="exec"):
            calls.append((script, timeout))
            clock[0] += tick
            if script.startswith("umask 077\n"):
                return 0, f"{len(payload)} {hashlib.sha256(payload).hexdigest()}\n", ""
            m = re.fullmatch(r"tail -c \+([0-9]+) '[^']+' \| head -c ([0-9]+) \| base64 -w0\n", script)
            if m:
                start = int(m.group(1)) - 1
                return 0, base64.b64encode(payload[start:start + int(m.group(2))]).decode(), ""
            if script.startswith("rm -f '/run/") and on_remove is not None:
                raise on_remove
            return 0, "", ""
        cls = type("G", (pk.Instance,), {"exec": exec, "read_chunk": lambda inst: 1})
        return cls("node", 9001, "g", mock.Mock()), calls

    def test_each_read_gets_no_more_than_whats_left_of_the_deadline(self):
        """A read's timeout is READ_TIMEOUT or what's left of READ_DEADLINE, whichever is less: three reads, each
        taking 25 s of a 60 s deadline, get 60, 35 and 10 s; the removal gets READ_TIMEOUT."""
        self.patch("READ_DEADLINE", 60)
        self.assertGreater(pk.READ_TIMEOUT, 60)
        clock = [1000.0]
        g, calls = self.large_guest(b"abc", clock, tick=25)
        with mock.patch("time.monotonic", lambda: clock[0]):
            self.assertEqual(g.exec_large("true", 60, "build"), (0, "abc", ""))
        reads = [t for s, t in calls if s.startswith("tail -c +")]
        self.assertEqual(reads, [60, 35, 10])
        self.assertTrue(calls[-1][0].startswith("rm -f '/run/"), calls[-1])
        self.assertEqual(calls[-1][1], pk.READ_TIMEOUT)

    def test_a_stop_while_the_output_file_is_removed_goes_on_up(self):
        """The removal's own failure (an agent error, a timeout) is let go: the file is in the instance's tmpfs. A
        BuildFailed there is systemd stopping the run, which is passed on, not swallowed."""
        g, calls = self.large_guest(b"abc", [0.0], on_remove=subprocess.CalledProcessError(1, ["qm"]))
        self.assertEqual(g.exec_large("true", 60, "build"), (0, "abc", ""), "a failed removal is let go")
        for e in (json.JSONDecodeError("Expecting value", "", 0), KeyError("pid"), OSError(5, "Input/output error")):
            with self.subTest(type(e).__name__):   # an answer that isn't the agent's JSON: the output arrived whole
                g, calls = self.large_guest(b"abc", [0.0], on_remove=e)
                try:
                    got = g.exec_large("true", 60, "build")
                except (ValueError, KeyError, OSError) as raised:
                    got = raised
                self.assertEqual(got, (0, "abc", ""), "the removal's failure doesn't replace the output")
        g, calls = self.large_guest(b"abc", [0.0], on_remove=pk.BuildFailed("stopped", "build", "SIGTERM"))
        with self.assertRaises(pk.BuildFailed) as cm:
            g.exec_large("true", 60, "build")
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertTrue(calls[-1][0].startswith("rm -f '/run/"), "raised by the removal, after the reads")

    def test_output_the_agent_cut_comes_back_marked_and_parsers_refuse_it(self):
        """exec-status's out-truncated or err-truncated: exec returns the output and exit code as they are (a step
        that reads only the exit code behaves as before), with inst.cut naming the streams cut, reset by the next
        exec; a caller that parses the stdout refuses a cut one (stdout_cut): the CVE scan records unknown, a read of
        a guest's file fails. A cut stderr alone doesn't stop a parser."""
        answers = []

        def agent(inst, step, method, sub, *args):
            return {"pid": 7} if method == "create" else answers.pop(0)
        g = type("G", (pk.Instance,), {"agent": agent})("node", 9001, "g", mock.Mock())
        for flags, code, cut in (({"out-truncated"}, 0, ("stdout",)), ({"err-truncated"}, 0, ("stderr",)),
                                 ({"out-truncated", "err-truncated"}, 0, ("stdout", "stderr")),
                                 ({"out-truncated", "err-truncated"}, 3, ("stdout", "stderr")), (set(), 0, ())):
            answers.append({"exited": 1, "exitcode": code, "out-data": "a\n", "err-data": "e\n",
                            **{f: True for f in flags}})
            self.assertEqual(g.exec("true", 60, "test-1"), (code, "a\n", "e\n"), flags)
            self.assertEqual((g.cut, pk.stdout_cut(g)), (cut, "stdout" in cut), (flags, code))

        log = mock.Mock()
        for cut, unknown in ((("stdout",), True), (("stdout", "stderr"), True), (("stderr",), False)):
            inst = mock.Mock(cut=cut)
            inst.exec.return_value = (0, "", "")
            got = pk.cve_scan(inst, "debian-13-genericcloud", log)
            self.assertEqual(got.get("unknown"), "failed" if unknown else None, (cut, got))
            if unknown:
                self.assertEqual(got["error"], "output cut by the guest agent")
            else:
                self.assertEqual(got["fixable"], 0, "stderr cut alone: the stdout is parsed")
        g = mock.Mock(cut=("stdout",))
        g.name = "w"
        g.exec.return_value = (0, "{}", "")
        with self.assertRaisesRegex(pk.BuildFailed, "w: /etc/x: cut by the guest agent"):
            pk.read_guest(g, "/etc/x", "pool state")
        g.cut = ()
        self.assertEqual(pk.read_guest(g, "/etc/x", "pool state"), "{}")

    def test_a_baseline_script_that_fails_reads_nothing_and_leaves_nothing(self):
        self.node(fail=["build|sha256sum | gzip -9 | base64"])   # "<kind>|<substring>": the script has "|"s too
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        st = self.node()
        self.assertNotIn("reads_large", st, "no size and sha256 to read")
        self.assertEqual(st["large_files"], {})
        self.assertEqual(len(st["large_removed"]), 1, "removed by pvebakery too, not only by the script")

    # ---- the security-fix trigger
    def test_a_security_fix_makes_a_pipeline_due(self):
        self.run_it()   # the image has bash 5.2.37-2
        tree = self.tree
        state = self.state()
        sec = pk.pending_security(tree, {"debian-security": {"bash": "5.2.37-2+deb13u1", "zsh": "9"}})
        (name, decision, reasons), = pk.plan(tree, state, SRCS, NOW, (), sec)
        self.assertEqual(decision, "build")
        self.assertIn("security fixes: bash 5.2.37-2 → 5.2.37-2+deb13u1", reasons[0])
        sec = pk.pending_security(tree, {"debian-security": {"bash": "5.2.37-2"}})
        self.assertEqual(pk.plan(tree, state, SRCS, NOW, (), sec)[0][1], "up to date", "same version: nothing")
        sec = pk.pending_security(tree, {"debian-security": {"bash": "5.2.37-1"}})
        self.assertEqual(pk.plan(tree, state, SRCS, NOW, (), sec)[0][1], "up to date", "older in security: nothing")

    def test_debian_version_order(self):
        for a, b, want in (("1.0", "1.0~rc1", 1), ("1:1.0", "2.0", 1), ("3.0.15-1~deb13u1", "3.0.15-1", -1),
                           ("3.0.15-1+deb13u2", "3.0.15-1+deb13u1", 1), ("0.9", "0.10", -1), ("1.0", "1.0", 0)):
            self.assertEqual(pk.deb_cmp(a, b), want, (a, b))

    def test_the_epoch_ends_at_the_first_colon(self):
        self.assertEqual(pk.deb_cmp("1:2.3:4-1", "1:2.3:4-2"), -1)
        self.assertEqual(pk.deb_cmp("1:2.3:4-1", "2.3.5-1"), 1, "epoch 1 against 0")
        for bad in ("x:1.0", "2.3:5-1", "1.0-a:b", "", "a1.0"):
            with self.assertRaises(ValueError, msg=bad):
                pk.deb_cmp(bad, "1.0")

    def test_a_version_that_doesnt_parse_is_skipped_not_raised(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            fixes = pk.security_fixes({"image": "i", "packages": ["bash x:1", "zsh 5.9-1", "vim 2:9.1-1"]},
                                      {"bash": "5.2", "zsh": "5.9-2", "vim": "2:9.1:bad!-1"})
            self.assertEqual(fixes, [("zsh", "5.9-1", "5.9-2")])
            self.assertEqual(pk.parse_packages("Package: a\nVersion: x:1\n\nPackage: b\nVersion: 1.0\n"), {"b": "1.0"})
        self.assertIn("bash", err.getvalue())

    def test_run_due_finishes_with_a_version_that_doesnt_parse(self):
        self.run_it()   # the hello pipeline's newest manifest is this build's
        path = os.path.join(self.d, "sources.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"debian-13-genericcloud": {"version": "20261015-2632"},
                       "debian-security": {"bash": "1:bad!", "base-files": "13.8+deb13u1"}}, f)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(pk, "check_all", lambda root: self.tree):
            rc = pk.main(["run", "--due", "--state", pk.STATE, "--sources-file", path, "--now", "2026-10-16T13:00"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("bash: not a Debian version: '1:bad!'; skipped", err.getvalue())

    def test_the_package_list_is_installed_packages_only(self):
        bindir = os.path.join(self.d, "fakebin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "dpkg-query")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
        with open(fake, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nprintf 'ii  bash 5.2.37-2\\nrc  oldlib 1.0-1\\nhi  zsh 5.9-1\\niiR vim 2:9.1-1\\n'\n")
        os.chmod(fake, 0o755)
        r = subprocess.run(["bash", "-c", pk.PACKAGE_LIST], capture_output=True, text=True, timeout=30, env=env)
        # held (hi) and reinst-required (iiR) are installed too; rc isn't
        self.assertEqual((r.returncode, r.stdout), (0, "bash 5.2.37-2\nzsh 5.9-1\nvim 2:9.1-1\n"), r.stderr)
        with open(fake, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 2\n")
        r = subprocess.run(["bash", "-c", pk.PACKAGE_LIST], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 2, "a failing dpkg-query fails the step (pipefail)")

    def test_the_snapd_purge_refuses_to_take_other_packages(self):
        """PURGE_SNAPD itself, under bash with a fake dpkg-query and apt-get: purges snapd alone; refuses (exit 1,
        nothing purged) when the simulation would remove another package; stops when the simulation fails; does
        nothing when snapd isn't installed."""
        bindir = os.path.join(self.d, "fakebin")
        os.makedirs(bindir)
        log = os.path.join(self.d, "apt.log")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log)

        def fakes(status, sim, sim_rc=0):
            for name, body in (("dpkg-query", f"printf '%s' '{status}'\n"),
                               ("apt-get", 'echo "$*" >> "$FAKE_LOG"\n'
                                           f'case "$*" in *" -s "*|-s*) printf \'{sim}\'; exit {sim_rc};; esac\n')):
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(bindir, name), 0o755)
            if os.path.exists(log):
                os.remove(log)
            r = subprocess.run(["bash", "-c", "set -eu\n" + pk.PURGE_SNAPD.replace("rm -rf /", "true /")
                                .replace("rm -f /", "true /")], capture_output=True, text=True, timeout=30, env=env)
            ran = ""
            if os.path.exists(log):
                with open(log, encoding="utf-8") as f:
                    ran = f.read()
            return r, ran
        r, ran = fakes("install ok installed", "Purg snapd [2.77.1]\\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("purge -y -q snapd", ran)
        r, ran = fakes("install ok installed", "Purg snapd [2.77.1]\\nRemv some-app [1.0]\\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("purging snapd would also remove: some-app; set keepSnapd: true", r.stderr)
        self.assertNotIn("-y -q", ran, "nothing purged")
        r, ran = fakes("install ok installed", "E: broken\\n", sim_rc=100)
        self.assertEqual(r.returncode, 100, "a failed simulation stops the step")
        self.assertNotIn("-y -q", ran)
        r, ran = fakes("deinstall ok config-files", "")
        self.assertEqual((r.returncode, ran), (0, ""), "not installed: nothing asked of apt")

    def test_a_fix_the_image_cant_take_doesnt_rebuild_it_again(self):
        self.patch("security_index", lambda name: {"bash": "5.2.37-2+deb13u1"})   # the stub image keeps 5.2.37-2
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.state()["hello"]["securityTried"], {"bash": "5.2.37-2+deb13u1"})
        pk.check_state(self.state(), "state")
        sec = pk.pending_security(self.tree, {"debian-security": {"bash": "5.2.37-2+deb13u1"}}, self.state())
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW, ("hello",), sec)[0][1], "up to date",
                         "tried: not again")
        sec = pk.pending_security(self.tree, {"debian-security": {"bash": "5.2.37-2+deb13u2"}}, self.state())
        (_, decision, reasons), = pk.plan(self.tree, self.state(), SRCS, NOW, ("hello",), sec)
        self.assertEqual(decision, "build", "a newer fix is a new input")
        self.assertIn("bash 5.2.37-2 → 5.2.37-2+deb13u2", reasons[0])

    def test_a_fix_a_lagging_mirror_didnt_offer_isnt_recorded_as_tried(self):
        # The index says +deb13u1, the build instance's apt only knows 5.2.37-2
        self.patch("security_index", lambda name: {"bash": "5.2.37-2+deb13u1"})
        self.node(madison=" bash | 5.2.37-2 | http://deb.debian.org/debian trixie/main amd64 Packages\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello"]["securityTried"], {})
        self.assertIn("apt here doesn't offer bash 5.2.37-2+deb13u1 yet", out)
        sec = pk.pending_security(self.tree, {"debian-security": {"bash": "5.2.37-2+deb13u1"}}, self.state())
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW, ("hello",), sec)[0][1], "build",
                         "still due: the next run tries again")

    def test_apt_not_answering_keeps_the_old_rule(self):
        self.patch("security_index", lambda name: {"bash": "5.2.37-2+deb13u1"})
        self.node(fail=["build|apt-cache madison"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello"]["securityTried"], {"bash": "5.2.37-2+deb13u1"})
        self.assertIn("apt-cache madison failed", out)

    def test_a_package_name_apt_would_misread_is_never_passed_to_it(self):
        b = mock.Mock()
        b.exec.return_value = (0, "", "")
        seen = pk.apt_seen(b, ["bash 5.2.37-2", "-o 1"], {"bash": "5.2.37-2+deb13u1", "-o": "2"},
                           pk.RunLog(lambda x: None))
        self.assertEqual(b.exec.call_args[0][0], "set -e\napt-cache madison bash\n")
        self.assertEqual(seen, {"-o": {"2"}}, "counted as tried, so it can't rebuild on every run")
        self.assertEqual(pk.security_tried(["bash 5.2.37-2", "-o 1"], {"bash": "5.2.37-2+deb13u1", "-o": "2"}, None,
                                           seen), {"-o": "2"})

    def test_without_the_index_a_build_keeps_what_it_tried(self):
        self.patch("security_index", lambda name: {"bash": "5.2.37-2+deb13u1"})
        self.run_it()

        def down(name):
            raise OSError("no route")
        self.patch("security_index", down)
        self.patch("next_build", lambda rn, prev: 2)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.state()["hello"]["securityTried"], {"bash": "5.2.37-2+deb13u1"})

    def test_a_newer_fix_retries_a_failed_build(self):
        self.run_it()   # a good image with bash 5.2.37-2
        self.patch("security_index", lambda name: {"bash": "5.2.37-2+deb13u1"})
        self.node(fail=["test|http://127.0.0.1:8080/"])
        self.patch("next_build", lambda rn, prev: 2)
        self.assertEqual(self.run_it()[0], 1)
        st = self.state()
        self.assertEqual(st["hello"]["failed"]["security"], {"bash": "5.2.37-2+deb13u1"})
        pk.check_state(st, "state")
        sec = pk.pending_security(self.tree, {"debian-security": {"bash": "5.2.37-2+deb13u1"}}, st)
        self.assertEqual(pk.plan(self.tree, st, SRCS, NOW, ("hello",), sec)[0][1], "failed",
                         "the same fixes: not again")
        later = NOW + datetime.timedelta(days=31)   # due by its age; without an index the fixes count as unchanged
        self.assertEqual(pk.plan(self.tree, st, SRCS, later, ("hello",), None)[0][1], "failed", "no index")
        sec = pk.pending_security(self.tree, {"debian-security": None}, st)
        self.assertEqual(pk.plan(self.tree, st, SRCS, later, ("hello",), sec)[0][1], "failed",
                         "its own index unread: the fixes count as unchanged")
        sec = pk.pending_security(self.tree, {"debian-security": {"bash": "5.2.37-2+deb13u2"}}, st)
        self.assertEqual(pk.plan(self.tree, st, SRCS, NOW, ("hello",), sec)[0][1], "build", "a newer fix retries")

    def test_an_unreadable_security_index_alerts_the_same_day(self):
        def broken(name):
            raise ValueError("parsed to 0 packages")
        self.patch("security_index", broken)
        self.daily()
        self.daily(NOW + datetime.timedelta(hours=3))
        self.assertIn("debian-security unreadable (ValueError: parsed to 0 packages)", self.err.getvalue())
        warns = [t for a, t in self.posts if a and "security index" in t]
        self.assertEqual(len(warns), 1, "once a day")
        self.assertIn("unreadable and never read (ValueError: parsed to 0 packages)", warns[0])

    def test_an_unreachable_security_index_alerts_after_two_days(self):
        self.daily()   # read today

        def down(name):
            raise urllib.error.URLError("timed out")
        self.patch("security_index", down)
        self.daily(NOW + datetime.timedelta(days=1))
        self.assertIn("debian-security unreadable (URLError: ", self.err.getvalue())
        self.assertFalse([t for a, t in self.posts if "security index" in t], "one day: transient")
        self.daily(NOW + datetime.timedelta(days=2))
        warns = [t for a, t in self.posts if "security index" in t]
        self.assertEqual(len(warns), 1)
        self.assertIn("unreachable since 2026-10-16T02:00Z", warns[0])
        self.patch("security_index", lambda name: {})
        self.daily(NOW + datetime.timedelta(days=3))
        self.assertNotIn("source:debian-security", pk.load_json(pk.daily_path()).get("alerted", {}), "back: reset")

    def test_a_404_or_a_short_index_is_not_transient(self):
        for code, want in ((404, False), (503, True)):
            e = urllib.error.HTTPError(pk.SECURITY["debian-security"].urls[0], code, "x", {}, io.BytesIO())
            self.addCleanup(e.close)
            self.assertEqual(pk.transient(e), want, code)
        self.assertFalse(pk.transient(ValueError("parsed to 3 packages")))

    # ---- one security index per parent
    def other_index(self):
        """hello's parent (the VM one) moved to a second security index, other-security; hello-ct's stays Debian's."""
        vm = pk.BUILTIN["debian-13-genericcloud"]
        other = pk.SecurityIndex(name="other-security", family="deb", urls=("https://example.org/Packages.xz",),
                                 title="Other's security index")
        for p in (mock.patch.dict(pk.BUILTIN, {vm.name: dataclasses.replace(vm, security=other.name)}),
                  mock.patch.dict(pk.SECURITY, {other.name: other})):
            p.start()
            self.addCleanup(p.stop)

    def test_a_pipeline_is_matched_against_its_own_parents_index_only(self):
        self.run_it()   # the image has bash 5.2.37-2
        self.other_index()
        self.assertEqual(pk.security_name(self.tree, "hello"), "other-security")
        fix = {"bash": "5.2.37-2+deb13u1"}
        sec = pk.pending_security(self.tree, {"debian-security": fix, "other-security": {"zsh": "9"}})
        self.assertEqual(sec, {}, "Debian's fix doesn't count for a parent on another index")
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW, ("hello",), sec)[0][1], "up to date")
        sec = pk.pending_security(self.tree, {"debian-security": {}, "other-security": fix})
        self.assertEqual(sec, {"hello": [("bash", "5.2.37-2", "5.2.37-2+deb13u1")]})
        sec = pk.pending_security(self.tree, {"debian-security": fix, "other-security": None})
        self.assertEqual(sec, {"hello": None}, "its own index unread: can't tell, nothing due")

    def test_a_build_reads_only_its_own_parents_index(self):
        self.other_index()
        asked = []
        self.patch("security_index", lambda name: asked.append(name) or {})
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(set(asked), {"other-security"})

    def test_daily_records_and_alerts_each_index_under_its_own_name(self):
        self.other_index()
        self.tree["pipelines"]["hello-ct"] = {**bakery.tree()["pipelines"]["hello-ct"], "enabled": True}

        def other_broken(name):
            if name == "other-security":
                raise ValueError("parsed to 0 packages")
            return {}
        self.patch("security_index", other_broken)
        self.daily()
        rec = pk.load_json(pk.daily_path())
        self.assertIn("debian-security", rec["sources"])
        self.assertNotIn("other-security", rec["sources"])
        warns = [t for a, t in self.posts if a and "security index" in t]
        self.assertEqual(len(warns), 1, warns)
        self.assertIn("Other's security index unreadable", warns[0])
        self.assertIn("source:other-security", rec["alerted"])
        self.assertNotIn("source:debian-security", rec["alerted"])

    def test_a_disabled_pipelines_index_isnt_read(self):
        self.other_index()   # only hello is enabled: Debian's index has no enabled pipeline left
        asked = []
        self.patch("security_index", lambda name: asked.append(name) or {})
        self.daily()
        self.assertEqual(asked, ["other-security"])

    def test_step_scripts(self):
        s = pk.step_script("ExecuteBash", {"commands": ["a", "b"]})
        self.assertTrue(s.startswith("set -euo pipefail\ntrap '") and s.endswith("' ERR\na\nb\n"), s)
        # A silent check that fails names its line (and only its line), as bash runs it in the instance; one that
        # passes, or a failure an || handles, says nothing (else a failed build's log could be empty)

        def run(cmds):
            r = subprocess.run(["bash", "-c", pk.step_script("ExecuteBash", {"commands": cmds})],
                               capture_output=True, text=True, timeout=10)
            return r.returncode, r.stdout, r.stderr
        self.assertEqual(run(["true", "test -z x", "echo no"]),
                         (1, "", "step: failed at line 2 of its commands (exit 1)\n"))
        self.assertEqual(run(["true", "grep -q nothing /dev/null || true", "test -n \"$(echo secret)\"", "! false"]),
                         (0, "", ""))
        self.assertEqual(run(["true", "true", "grep -qx secret-text /dev/null"]),
                         (1, "", "step: failed at line 3 of its commands (exit 1)\n"))
        s = pk.step_script("CreateFile", [{"path": "/etc/x y", "content": "it's", "permissions": "0640",
                                           "owner": "root", "group": "adm"}])
        self.assertIn("printf %s 'it'\\''s' > '/etc/x y'", s)
        self.assertIn("chmod '0640' '/etc/x y'", s)
        self.assertIn("chown 'root':'adm' '/etc/x y'", s)

    def test_a_vm_step_runs_under_umask_022_whatever_the_agents(self):
        """Rocky Linux 10's qemu-guest-agent runs with UMask=0077 (its unit, seen on the first real build,
        2026-12-17): a CreateFolder's `mkdir -p` made the missing /var/www 0700 and the hello page's DynamicUser got
        a 404. exec runs every script under umask 022, as a container's pct exec and a root login do."""
        sent = []

        def agent(step, method, sub, *args):
            if sub == "exec":
                sent.append(args[args.index("--input-data") + 1])
                r = subprocess.run(["bash", "-c", "umask 077\nexec bash"], input=sent[-1], capture_output=True,
                                   text=True, timeout=30)
                self.done = {"exited": 1, "exitcode": r.returncode, "out-data": r.stdout, "err-data": r.stderr}
                return {"pid": 1}
            return self.done
        inst = pk.Instance(LOCAL, 9900, "t", print)
        inst.agent = agent
        leaf = os.path.join(self.d, "var", "www", "hello")
        rc, out, err = inst.exec(pk.step_script("CreateFolder", [{"path": leaf, "permissions": "0755"}]), 30)
        self.assertEqual(rc, 0, err)
        self.assertEqual(os.stat(os.path.dirname(leaf)).st_mode & 0o777, 0o755, "the missing parent 0755")
        self.assertEqual(inst.exec("umask", 30)[1], "0022\n")
