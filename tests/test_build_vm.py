"""A VM image's build on a stub node, first half: the build, its test instance and publishing; component files; test
secrets; failures and how they're recorded and retried; the run lock and systemd's stop; `run --due` and back-offs;
distribution to the other nodes and the lifecycle. test_build_vm_more.py has the rest."""
import base64
import dataclasses
import datetime
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import SECRET, SECRET_TEXT, SRCS, Helpers
from bakery import LOCAL, NOW, OTHER, VM_PARENT, pk

PAGE = "/var/www/hello/index.html"   # what hello's build phase writes (step Page)


def tgz(name, data):
    """A gzip'd tar of one file, base64: a component's files as check_all reads them."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as t:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return base64.b64encode(raw.getvalue()).decode()


class Build(Helpers, bakery.BuildBase):
    def test_a_tree_without_a_commit_records_the_release(self):
        # A tree that isn't a git checkout has no COMMIT file: the log names pvebakery's release, never "commit ?"
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = pk.run_pipeline(self.tree, "hello", NOW, "")
        self.assertEqual(rc, 0, out.getvalue())
        line = next(ln for ln in out.getvalue().split("\n") if "building img-hello-1.0.0-1" in ln)
        self.assertRegex(line, r"\(recipe hello/1\.0\.0, pvebakery [^,]+\)$")
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual((m["commit"], m["pvebakery"]), ("", pk.release()))

    def test_builds_tests_and_publishes(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        img = os.path.join(self.d, "import_dir", "img-hello-1.0.0-1.qcow2")
        self.assertTrue(os.path.isfile(img), out)
        st = self.node()
        self.assertEqual(st["vms"], {}, "build and test instances destroyed")
        build, test = self.scripts("build"), self.scripts("test")
        self.assertIn("full-upgrade", build[0])
        self.assertIn(pk.KERNEL_BOOTS_DEB, build[1], "the kernel check, after the upgrade")
        self.assertIn(pk.OLD_KERNELS_DEB, build[2], "then the old kernels' purge, before the components")
        self.assertIn("mkdir -p '/var/www/hello'\nchmod '0755' '/var/www/hello'\n", build[3])
        self.assertIn(f"printf %s 'hello from pvebakery\n' > '{PAGE}'", build[4], "parameter filled in")
        self.assertIn("ExecStart=/usr/bin/python3 -m http.server 8080 --directory /var/www/hello\n", build[5],
                      "the default filled in")
        self.assertIn("\nsystemctl enable hello.service\n", build[6])
        self.assertIn("\nsystemd-analyze verify /etc/systemd/system/hello.service\n", build[7], "the validate phase")
        self.assertIn("purge -y -q unattended-upgrades", build[8], "rebuild, not patch")
        self.assertIn("apt-listchanges.timer", build[8], "it would disable itself on every guest")
        self.assertIn('systemctl mask "$u"', build[8], "apt's timers masked: a first boot's presets leave them off")
        self.assertIn("dpkg-query", build[9])
        self.assertIn("dpkg -S", build[10], "no package owns guest.config_dir, checked before the seal and baseline")
        self.assertIn("cloud-init clean", build[11])
        self.assertIn("sha256sum | gzip -9 | base64", build[12], "the baseline, after the seal")
        self.assertIn("set -euo pipefail", build[12], "never a partial baseline")
        self.assertIn("xargs -0 -r sha256sum", build[12], "an empty path records no lines, never sha256sum's stdin")
        self.assertIn("/etc/shadow-", pk.BASELINE_SKIP, "first boot's shadow backup is skipped")
        self.assertNotIn("/etc/shadow", pk.BASELINE_SKIP, "shadow itself stays in")
        self.assertNotIn("-path", build[12], "skips are matched afterwards, never with find's -path")
        self.assertNotIn("-xdev", build[12], "the same scope as the audit, which mounts /boot/efi too")
        self.assertEqual(len(test), 4, "the test step, launch templates hello's and hello-same's baked checks, "
                         "then the CVE scan")
        self.assertIn("test \"$got\" = 'hello from pvebakery'", test[0])
        for sc in test[1:3]:   # as the launch templates write them (wrapped by Instance.exec)
            self.assertIn("\nsystemctl is-active -q hello.service\n", sc)
        self.assertIn("debsecan", test[3])
        self.assertIn("test: launch template hello-same's baked health check passed", out)
        c = self.calls()
        self.assertIn(f"import-from=pvebakery:import/{VM_PARENT['file']}", c)
        run_dir = re.escape(os.path.join(self.d, "staging", "run_" + LOCAL)) + "_[0-9a-f-]{36}_[0-9]+_[0-9]+_[0-9]+"
        self.assertRegex(c, f"import-from={run_dir}/img-hello-1.0.0-1.qcow2,",
                         "the test instance boots the exported file, before it's published")
        self.assertIn("--tags pvebakery-build", c)
        self.assertEqual(c.count("qm disk resize"), 1, "only the build instance grows (3G parent -> 4G)")
        self.assertIn("scsi0 4G", c)
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual((m["image"], m["commit"], m["parent"]["version"]), ("img-hello-1.0.0-1", "abc1234def",
                                                                              "20261015-2632"))
        self.assertEqual(m["packages"], ["base-files 13.8", "bash 5.2.37-2"])
        with open(os.path.join(bakery.REPO, "VERSION"), encoding="utf-8") as f:
            self.assertEqual(m["pvebakery"], f.read().strip(), "the release that built it, with or without a commit")
        self.assertIn(f"pvebakery {m['pvebakery']}, commit abc1234def)", out)
        with open(img, "rb") as f:
            self.assertEqual(m["sha512"], hashlib.sha512(f.read()).hexdigest())
        s = self.state()["hello"]
        self.assertEqual((s["build"], s["image"], s["sources"]), (1, "img-hello-1.0.0-1",
                                                                  {"debian-13-genericcloud": "20261015-2632"}))
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.posts[0][0], "a notice, not an alert")
        self.assertIn("image img-hello-1.0.0-1 built and tested", self.posts[0][1])
        with open(os.path.join(self.d, "logs", "metrics.jsonl"), encoding="utf-8") as f:
            rec = json.loads(f.read().splitlines()[-1])
        self.assertEqual((rec["result"], rec["image"]), ("ok", "img-hello-1.0.0-1"))
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "staging emptied")

    def test_component_files_are_unpacked_before_each_of_its_phases(self):
        b64 = tgz("hello.txt", b"hi\n")
        self.tree["component_files"] = {("hello", "1.0.0"): b64}
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        build, test = self.scripts("build"), self.scripts("test")
        swap = f"mv '{pk.COMPONENT_DIR}/.hello.upload/new' '{pk.COMPONENT_DIR}/hello'"
        up = [i for i, sc in enumerate(build) if swap in sc]
        first = next(i for i, sc in enumerate(build) if "mkdir -p '/var/www/hello'" in sc)
        check = next(i for i, sc in enumerate(build) if "systemd-analyze verify" in sc)
        self.assertEqual(up, [first - 1, check - 1], "before the build phase and before the validate phase")
        self.assertIn(b64, build[up[0]])
        self.assertIn(f"rm -rf '{pk.COMPONENT_DIR}/hello'", build[up[0]], "an earlier phase's copy is replaced")
        self.assertIn("tar -xz", test[0], "and before the test phase, in the test instance")
        seal = next(i for i, sc in enumerate(build) if "cloud-init clean" in sc)
        self.assertIn("rm -rf /var/lib/apt/lists/* /tmp/*", build[seal], "the seal empties /tmp, files and all")

    def test_component_files_that_dont_unpack_fail_the_phase(self):
        self.tree["component_files"] = {("hello", "1.0.0"): "bm90IGEgdGFy"}
        self.node(fail=["build|sha256sum -c"])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("image pipeline hello failed at build (hello files)", self.posts[-1][1])

    def test_test_secrets_go_into_the_test_instance_only_on_tmpfs(self):
        self.secret_setup()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual(st["files"], {f"/run/pvebakery/secrets/{SECRET}": SECRET_TEXT})
        c = self.calls()
        test_vm = re.search(r"qm create (\d+) --name bake-hello-1-test", c).group(1)
        self.assertEqual(re.findall(r"qm guest exec (\d+) --pass-stdin 1", c), [test_vm],
                         "on stdin, test instance only")
        self.assertNotIn("NOT-A-REAL-VALUE", c + json.dumps(st["scripts"]) + out, "never an argument, script or log")
        t = c[c.index("--name bake-hello-1-test"):]
        self.assertLess(t.index("qm guest exec"), t.index("agent/exec --command bash"),
                        "written before the test phase runs (after wait_agent's probe, `--command true`)")
        self.assertLess(t.index("agent/exec --command true"), t.index("qm guest exec"), "the probe came first")

    def test_a_missing_test_secret_ends_the_build_before_anything_and_is_recorded_with_its_absence(self):
        # Recorded, so the daily run doesn't retry it and alert every time; the secret's presence is an input, so
        # adding the file starts a build
        self.secret_setup(present=False)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertNotIn("qm create", self.calls())
        self.assertIn(f"{SECRET} not readable", self.posts[-1][1])
        self.assertIn("adding it or making it readable starts a build", self.posts[-1][1])
        f = self.state()["hello"]["failed"]
        self.assertEqual((f["stage"], f["testSecrets"]), ("setup test secrets", {SECRET: False}))
        pk.check_state(self.state(), "state")   # the field passes the state's own check
        (_, decision, reasons), = pk.plan(self.tree, self.state(), SRCS, NOW)
        self.assertEqual(decision, "failed", "the same inputs: not started again")
        with open(os.path.join(pk.SECRETS_DIR, SECRET), "w", encoding="utf-8") as fh:
            fh.write(SECRET_TEXT)
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "build", "the secret added: a build")
        self.assertEqual(self.run_it()[0], 0, "and it builds")
        self.assertNotIn("failed", self.state()["hello"], "a good build clears the failure")

    def test_an_unreadable_test_secret_is_absent_and_fixing_it_starts_a_build(self):
        # Presence is what build() can open, so a permissions fix is a new input, not only an added file
        self.secret_setup()
        path = os.path.join(pk.SECRETS_DIR, SECRET)
        real_open = open

        def no_read(f, *a, **k):
            if f == path:
                raise PermissionError(13, "Permission denied", f)
            return real_open(f, *a, **k)
        with mock.patch("builtins.open", no_read):
            self.assertEqual(self.run_it()[0], 1)
            f = self.state()["hello"]["failed"]
            self.assertEqual(f["testSecrets"], {SECRET: False}, "there but unreadable: absent")
            self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "failed")
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "build", "readable again: a build")

    def test_a_secret_added_between_the_failed_read_and_the_record_is_still_recorded_absent(self):
        # The record says what build() saw, not a second look
        self.secret_setup(present=False)
        path = os.path.join(pk.SECRETS_DIR, SECRET)
        real = pk.record_failure

        def add_then_record(*a, **k):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x\n")
            return real(*a, **k)
        with mock.patch.object(pk, "record_failure", add_then_record):
            self.assertEqual(self.run_it()[0], 1)
        self.assertEqual(self.state()["hello"]["failed"]["testSecrets"], {SECRET: False})
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "build", "the file is there now: a build")

    def test_a_dry_run_that_cant_search_the_secrets_dir_counts_them_as_unchanged(self):
        # Without root the secrets directory can't be searched; the dry run says what a run as root would
        self.secret_setup()
        self.node(fail=["full-upgrade"])
        self.assertEqual(self.run_it()[0], 1)
        real_access = os.access
        with mock.patch.object(pk.os, "access", lambda f, m, *a, **k: False if f == pk.SECRETS_DIR
                               else real_access(f, m, *a, **k)):
            self.assertIsNone(pk.secrets_present(self.tree["pipelines"]["hello"]))
            self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "failed", "not 'build'")
        with mock.patch.object(pk.os, "stat", side_effect=PermissionError(13, "Permission denied")):
            self.assertFalse(pk.secrets_dir_searchable(), "a directory above it refusing the caller: can't tell")

    def test_a_missing_secrets_dir_is_every_secret_absent_not_cant_tell(self):
        # A removed secrets directory is a real answer, so a failure with the secret there retries
        self.secret_setup()
        self.node(fail=["full-upgrade"])
        self.assertEqual(self.run_it()[0], 1)
        shutil.rmtree(pk.SECRETS_DIR)
        self.assertEqual(pk.secrets_present(self.tree["pipelines"]["hello"]), {SECRET: False})
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "build")

    def test_a_secret_removed_after_a_failure_with_it_retries_and_old_records_count_as_unchanged(self):
        self.secret_setup()
        self.node(fail=["full-upgrade"])
        self.assertEqual(self.run_it()[0], 1)
        state = self.state()
        self.assertEqual(state["hello"]["failed"]["testSecrets"], {SECRET: True})
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "failed")
        del state["hello"]["failed"]["testSecrets"]   # a failure recorded without the field
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "failed", "no field: the same secrets")
        os.remove(os.path.join(pk.SECRETS_DIR, SECRET))
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "build", "presence changed: a retry")

    def test_the_state_check_refuses_a_bad_test_secrets_record(self):
        rec = {"hello": {"failed": {"recipe": "hello/1.0.0", "sources": {}, "at": "2026-11-02T10:00",
                                    "stage": "setup test secrets", "testSecrets": {"tok": "yes"}}}}
        with self.assertRaises(pk.Invalid):
            pk.check_state(rec, "state")
        rec["hello"]["failed"]["testSecrets"] = {"tok": False}
        pk.check_state(rec, "state")

    def test_a_fixed_baked_check_retries_a_build_that_failed_on_it(self):
        """The recipe's baked checks are an input of a recorded failure, so fixing one in a launch template retries
        the build; a record without the field counts as the same checks."""
        self.node(fail=["test|systemctl is-active -q hello.service"])
        self.assertEqual(self.run_it()[0], 1)
        state = self.state()
        self.assertEqual(state["hello"]["failed"]["baked"], pk.baked_inputs(self.tree, "hello"))
        pk.check_state(state, "state")
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "failed", "the same checks: not again")
        old = dict(state, hello=dict(state["hello"], failed={k: v for k, v in state["hello"]["failed"].items()
                                                             if k != "baked"}))
        self.assertEqual(pk.plan(self.tree, old, SRCS, NOW)[0][1], "failed", "no field: the same checks")
        self.tree["launch-templates"]["hello"]["healthCheck"] = {"baked": "systemctl is-enabled -q hello.service"}
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "build", "a fixed check retries")
        state["hello"]["failed"]["baked"] = 1
        with self.assertRaises(pk.Invalid):
            pk.check_state(state, "state")

    def test_the_manifest_records_the_recipes_expects_secrets(self):
        """A recipe version's expectsSecrets goes into its images' manifests, for an audit; none declared, no field."""
        self.tree["recipes"]["hello"]["1.0.0"]["expectsSecrets"] = ["db-password", "app.env"]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["expectsSecrets"], ["db-password", "app.env"])
        del self.tree["recipes"]["hello"]["1.0.0"]["expectsSecrets"]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-2.json"), encoding="utf-8") as f:
            self.assertNotIn("expectsSecrets", json.load(f))

    def test_reset_is_measured_on_the_test_instance(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        v = re.search(r"qm create (\d+) --name bake-hello-1-test", c).group(1)
        c = c[c.index("--name bake-hello-1-test"):]   # the build instance had the same VMID before it
        verbs = "shutdown|snapshot|rollback|start|stop|destroy"
        seq = [ln.split()[1] for ln in c.splitlines() if re.match(rf"qm ({verbs}) {v}\b", ln)]
        self.assertEqual(seq, ["start", "shutdown", "snapshot", "start", "rollback", "start", "rollback", "start",
                               "rollback", "start", "stop", "destroy"])
        self.assertIn(f"qm snapshot {v} clean", c)
        self.assertEqual(c.count(f"qm rollback {v} clean"), pk.RESET_ROUNDS)
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            reset = json.load(f)["reset"]
        self.assertEqual(len(reset["rounds"]), pk.RESET_ROUNDS)
        self.assertEqual(set(reset), {"rounds", "median", "worst"})
        self.assertIn(f"reset {reset['median']} s (rollback to agent", self.posts[0][1])

    def test_files_come_back_after_a_reboot_step(self):
        # a real archive: the manifest lists its files' sha256
        self.tree["component_files"] = {("hello", "1.0.0"): tgz("x", b"x")}
        doc = self.tree["components"]["hello"]["1.0.0"]
        build = next(ph for ph in doc["phases"] if ph["name"] == "build")
        build["steps"] = [{"name": "Again", "action": "Reboot", "inputs": {}}] + build["steps"]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        ups = [sc for sc in self.scripts("build") if "tar -xz" in sc]
        self.assertEqual(len(ups), 3, "build phase, again after its reboot, then validate")

    def test_an_error_while_measuring_isnt_a_build_failure(self):
        real = pk.Instance.shutdown

        def shutdown(inst):   # the test instance's status answer unreadable; the build instance's fine
            if inst.name.endswith("-test"):
                raise ValueError("Expecting value")
            return real(inst)
        with mock.patch.object(pk.Instance, "shutdown", shutdown):
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("reset not measured", self.posts[0][1])

    def test_a_test_instance_with_secrets_is_destroyed_even_if_instances_are_kept(self):
        self.secret_setup()
        self.tree["infrastructure"]["default"] = dict(self.tree["infrastructure"]["default"], terminateOnFailure=False)
        self.node(fail=["test|http://127.0.0.1:8080/"])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertEqual(self.node()["vms"], {})

    def test_test_secrets_dont_change_keeping_a_failed_build_instance(self):
        self.secret_setup()
        self.tree["infrastructure"]["default"] = dict(self.tree["infrastructure"]["default"], terminateOnFailure=False)
        self.node(fail=[f"build|> '{PAGE}'"])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertEqual([v["name"] for v in self.node()["vms"].values()], ["bake-hello-1-build"], "kept, as asked")

    def test_a_reset_that_cant_be_measured_is_recorded_not_a_failure(self):
        self.node(snapshot_fail=True)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            reset = json.load(f)["reset"]
        self.assertIn("snapshot feature is not available", reset["error"])
        self.assertIn("reset not measured", self.posts[0][1])
        self.assertEqual(self.node()["vms"], {}, "the test instance is destroyed all the same")

    def test_next_build_of_the_same_recipe_is_number_two(self):
        self.run_it()
        rc, _ = self.run_it()
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.d, "import_dir", "img-hello-1.0.0-2.qcow2")))

    def test_a_failing_baked_health_check_publishes_nothing(self):
        """Launch template hello's baked check runs in the test instance; failing, it fails the build, as the
        component's own tests do, before anything is published or any guest refreshed onto it."""
        self.node(fail=["test|systemctl is-active -q hello.service"])
        f = self.assert_failed_cleanly(self.run_it()[0], "test (hello baked health check)")
        self.assertEqual(f["stage"], "test hello baked health check")
        self.assertIn("`systemctl is-active -q hello.service`: exit 1", self.posts[-1][1], "which check, as written")
        self.assertNotIn("debsecan", "".join(self.scripts("test")), "stopped there")

    def test_failing_validate_publishes_nothing_and_alerts(self):
        self.node(fail=["build|systemd-analyze verify"])
        f = self.assert_failed_cleanly(self.run_it()[0], "validate (hello UnitIsValid)")
        self.assertEqual((f["recipe"], f["sources"], f["stage"]),
                         ("hello/1.0.0", {"debian-13-genericcloud": "20261015-2632"}, "validate hello UnitIsValid"))

    def test_failing_test_phase_publishes_nothing_and_alerts(self):
        self.node(fail=["test|http://127.0.0.1:8080/"])
        f = self.assert_failed_cleanly(self.run_it()[0], "test (hello PageIsServed)")
        self.assertEqual(f["stage"], "test hello PageIsServed")
        self.assertIn("-test", "".join(n for n, _ in self.node()["scripts"]), "the test instance ran")

    def test_failed_inputs_arent_retried_by_the_deploy_until_one_changes(self):
        self.node(fail=["full-upgrade"])
        self.assertEqual(self.run_it()[0], 1)
        state = self.state()
        (name, decision, reasons), = pk.plan(self.tree, state, SRCS, NOW)
        self.assertEqual(decision, "failed")
        self.assertIn("pvebakery run hello", reasons[0])
        srcs = {"debian-13-genericcloud": {"version": "20261101-2700"}}
        self.assertEqual(pk.plan(self.tree, state, srcs, NOW)[0][1], "build", "a new parent retries")

    def test_a_config_dir_no_package_owns_passes_and_is_checked_before_the_baseline(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        names = [sc for _, sc in self.node()["scripts"]]
        check = next(i for i, sc in enumerate(names) if "dpkg -S" in sc)
        self.assertIn("dir=/etc/pvebakery\n", names[check])
        self.assertLess(check, next(i for i, sc in enumerate(names) if "sha256sum | gzip -9 | base64" in sc))

    def test_a_config_dir_a_package_owns_fails_the_build_naming_both(self):
        self.node(dpkg_owned="pvebakery-tools: /etc/pvebakery\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        msg = self.posts[-1][1]
        self.assertIn("image pipeline hello failed at build", msg)
        self.assertIn("guest.config_dir /etc/pvebakery belongs to package pvebakery-tools in the image", msg)
        self.assertIn("then run this pipeline again by hand with pvebakery run", msg)
        self.node(dpkg_owned="diversion by site-tools from: /etc/pvebakery/a\n")
        self.run_it()
        self.assertIn("belongs to package site-tools in the image", self.posts[-1][1], "a diversion's package")
        self.node(dpkg_owned=None, fail=["dpkg -S"])   # exit 1 from anywhere else: can't tell, never "owned"
        self.run_it()
        self.assertIn("can't tell whether a package owns guest.config_dir /etc/pvebakery (exit 1", self.posts[-1][1])
        self.assertFalse(any("sha256sum | gzip -9 | base64" in sc for _, sc in self.node()["scripts"]),
                         "no baseline, no image")
        self.assertEqual(self.node()["vms"], {})

    def test_no_dpkg_or_a_dpkg_error_fails_closed(self):
        for kw, why in (({"no_dpkg": True}, "no dpkg in the image"), ({"dpkg_error": True}, "dpkg -S failed")):
            with self.subTest(why=why):
                self.node(**kw)
                rc, out = self.run_it()
                self.assertEqual(rc, 1)
                self.assertIn(f"can't tell whether a package owns guest.config_dir /etc/pvebakery ({why}",
                              self.posts[-1][1])
                self.node(no_dpkg=False, dpkg_error=False)

    def test_the_config_dir_is_made_0755_and_roots_for_the_baseline(self):
        """OWNED_CHECK under bash with a fake dpkg (chown left out: CI isn't root): unowned, guest.config_dir is made
        0755 whatever the umask, or set 0755 when a component left it 0700 or g+s; one that's a symlink or a file is
        refused (exit 6) and left as it is; owned (exit 5), nothing is made. The build fails on 6 and 7, naming why."""
        bindir = os.path.join(self.d, "fakebin")
        os.makedirs(bindir)
        dpkg = os.path.join(bindir, "dpkg")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])

        def run(d, owned=""):
            with open(dpkg, "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\nprintf '%s' '{owned}'\n" + ("exit 0\n" if owned else "exit 1\n"))
            os.chmod(dpkg, 0o755)
            script = pk.OWNED_CHECK.replace("@DIR@", d).replace("chown 0:0 ", "true ")
            self.assertNotEqual(script, pk.OWNED_CHECK.replace("@DIR@", d), "the chown was left out")
            return subprocess.run(["bash", "-c", "umask 077\n" + script], capture_output=True, text=True, timeout=30,
                                  env=env).returncode
        made = os.path.join(self.d, "etc-made")
        self.assertEqual(run(made), 0)
        self.assertEqual(os.stat(made).st_mode & 0o7777, 0o755, "made 0755 under umask 077")
        tight = os.path.join(self.d, "etc-tight")
        os.mkdir(tight, 0o700)
        self.assertEqual(run(tight), 0)
        self.assertEqual(os.stat(tight).st_mode & 0o7777, 0o755, "a component's 0700 set to 0755")
        sgid = os.path.join(self.d, "etc-sgid")
        os.mkdir(sgid)
        os.chmod(sgid, 0o2755)
        self.assertEqual(run(sgid), 0)
        self.assertEqual(os.stat(sgid).st_mode & 0o7777, 0o755, "a component's g+s cleared too (GNU chmod keeps it "
                         "on a directory for a four-digit mode)")
        link, file = os.path.join(self.d, "etc-link"), os.path.join(self.d, "etc-file")
        os.symlink(tight, link)
        open(file, "w").close()
        os.chmod(tight, 0o700)
        for p in (link, file):
            self.assertEqual(run(p), 6, p)
        self.assertTrue(os.path.islink(link) and os.path.isfile(file))
        self.assertEqual(os.stat(tight).st_mode & 0o7777, 0o700, "a link's target is never changed")
        owned = os.path.join(self.d, "etc-owned")
        self.assertEqual(run(owned, owned="tools: " + owned + "\n"), 5)
        self.assertFalse(os.path.lexists(owned), "owned: nothing made")

        class Inst:
            def __init__(self, code, err=""):
                self.r = (code, "", err)

            def exec(self, script, timeout, step):
                return self.r
        with self.assertRaisesRegex(pk.BuildFailed, "guest.config_dir /etc/pvebakery is in the image but isn't a dir"):
            pk.check_config_dir_unowned(Inst(6), mock.Mock())
        with self.assertRaisesRegex(pk.BuildFailed, "couldn't be made 0755 and root's: .*read-only file system"):
            pk.check_config_dir_unowned(Inst(7, "chmod: read-only file system\n"), mock.Mock())
        log = mock.Mock()
        pk.check_config_dir_unowned(Inst(0), log)
        log.line.assert_called_once_with("build-config-dir: no package owns /etc/pvebakery; it's 0755 and root's "
                                         "in the image")

    def test_a_failing_command_is_a_recorded_stage_failure(self):
        bad = os.path.join(self.d, "qemu-img")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'qemu-img: no space left' >&2\nexit 1\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("image pipeline hello failed at build", self.posts[-1][1])
        self.assertIn("no space left", self.posts[-1][1])
        self.assertEqual(self.state()["hello"]["failed"]["stage"].split()[0], "build")
        self.assertEqual(self.node()["vms"], {})

    def test_an_os_error_is_a_recorded_stage_failure(self):
        # Not an error that starts the same build at every run. A TypeError or AttributeError (a bug in pvebakery)
        # still propagates, so the fixed code builds the same inputs.
        for e in (OSError(28, "No space left on device"), FileNotFoundError(2, "No such file")):
            with self.subTest(e=type(e).__name__):
                with mock.patch.object(pk, "free_vmid", side_effect=e):
                    rc, out = self.run_it()
                self.assertEqual(rc, 1, out)
                self.assertIn("image pipeline hello failed at build", self.posts[-1][1])
                self.assertEqual(self.state()["hello"]["failed"]["stage"], f"build {type(e).__name__}")
                self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "failed", "not started again")

    def test_a_bug_here_is_not_recorded_as_a_failure_of_the_inputs(self):
        # A TypeError is pvebakery's own bug: never stored as these inputs' failure
        with mock.patch.object(pk, "free_vmid", side_effect=TypeError("boom: NoneType")), \
                self.assertRaises(TypeError):   # passed on, never swallowed
            self.run_it()
        state = self.state() if os.path.exists(pk.STATE) else {}   # nothing written at all: nothing recorded
        self.assertNotIn("failed", state.get("hello", {}))

    def test_old_logs_are_pruned(self):
        old = os.path.join(pk.LOGS, "hello", "1.0.0-1-20260101T000000")
        os.makedirs(old)
        t = (NOW - datetime.timedelta(days=91)).timestamp()
        os.utime(old, (t, t))
        self.run_it()
        self.assertFalse(os.path.exists(old))
        self.assertEqual(len(os.listdir(os.path.join(pk.LOGS, "hello"))), 1, "this run's directory stays")

    def test_export_needs_a_zfspool(self):
        self.node(disk_type="lvmthin")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("isn't a zfspool", self.posts[-1][1])

    def test_failure_message_keeps_its_code_block_but_not_the_outputs_fences(self):
        self.node(fail=["build|full-upgrade"], err="boom ```break out``` here\n")
        self.run_it()
        text = self.posts[-1][1]
        self.assertEqual(text.count("```"), 2, text)
        self.assertIn("boom break out here", text)

    def test_a_failed_steps_error_on_stdout_is_posted(self):
        # apt runs dpkg on a pseudo-terminal: the real error is on stdout, stderr has only apt's summary and the
        # step's line; the progress around it is left out, and the post says where all of it is
        out = ("Reading package lists...\nBuilding dependency tree...\nSetting up grub-efi-amd64 (2.12-1) ...\n"
               "grub-install: error: cannot find EFI directory.\n"
               "dpkg: error processing package grub-efi-amd64 (--configure):\n"
               " installed grub-efi-amd64 package post-installation script subprocess returned error exit status 1\n"
               + "".join(f"Processing triggers for pkg{i} (1.0) ...\n" for i in range(12))
               + "Errors were encountered while processing:\n grub-efi-amd64\n")
        err = ("E: Sub-process /usr/bin/dpkg returned an error code (1)\n"
               "step: failed at line 1 of its commands (exit 100)\n")
        self.node(fail=["build|mkdir -p '/var/www/hello'"], fail_out=out, err=err)
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        text = self.posts[-1][1]
        self.assertIn("failed at build (hello PageDirectory)", text)
        for want in ("dpkg: error processing package grub-efi-amd64", "Errors were encountered while processing:",
                     "--- stderr ---", "E: Sub-process /usr/bin/dpkg returned an error code (1)",
                     "step: failed at line 1 of its commands (exit 100)"):
            self.assertIn(want, text)
        self.assertNotIn("Processing triggers", text, "apt's progress is left out")
        self.assertLess(text.index("Errors were encountered"), text.index("--- stderr ---"))
        path = re.search(r"all its output in (\S+\.log)", text).group(1)
        with open(path, encoding="utf-8") as f:
            self.assertIn("Processing triggers for pkg11", f.read(), "the step's log has all of it")

    def test_step_output(self):
        e = [f"e{i}" for i in range(10)]
        o = [f"o{i}" for i in range(10)]
        j = "\n".join
        self.assertEqual(pk.step_output("", j(e)), j(e[-8:]), "stderr alone: its tail, as before")
        self.assertEqual(pk.step_output(j(o), ""), j(o[-8:]))
        self.assertEqual(pk.step_output(j(o), j(e)), j(o[-3:] + ["--- stderr ---"] + e[-4:]), "8 lines at most")
        self.assertEqual(pk.step_output(j(o), "e0"), j(o[-6:] + ["--- stderr ---", "e0"]))
        self.assertEqual(pk.step_output("o0", j(e)), j(["o0", "--- stderr ---"] + e[-6:]))
        self.assertEqual(pk.step_output("Get:1 http://x y\nFetched 3 kB in 1s\n  Unpacking a ...\n", "E: x"),
                         "Fetched 3 kB in 1s\n  Unpacking a ...\n--- stderr ---\nE: x",
                         "progress only, with stderr: its last 2 lines kept all the same")
        hung = "".join(f"Setting up p{i} (1.0) ...\n" for i in range(20))
        self.assertEqual(pk.step_output(hung, j(e)), j(["Setting up p18 (1.0) ...", "Setting up p19 (1.0) ...",
                                                        "--- stderr ---"] + e[-5:]),
                         "the package that hung is named whatever stderr says; stderr gets the rest of the room")
        self.assertEqual(pk.step_output(hung, "debconf: delaying package configuration"),
                         "Setting up p18 (1.0) ...\nSetting up p19 (1.0) ...\n--- stderr ---\n"
                         "debconf: delaying package configuration")
        self.assertEqual(pk.step_output("Unpacking a ...\nSetting up a (1.0) ...\n", ""),
                         "Unpacking a ...\nSetting up a (1.0) ...", "progress only, no stderr: unfiltered")
        self.assertEqual(pk.step_output("Err:1 http://x y\n  404  Not Found\nE: Unable to fetch\n", ""),
                         "Err:1 http://x y\n  404  Not Found\nE: Unable to fetch", "apt's errors stay")

    def test_a_reboot_step_waits_for_the_agent(self):
        comp = self.tree["components"]["hello"]["1.0.0"]
        comp["phases"][0]["steps"].append({"name": "Restart", "action": "Reboot", "inputs": {}})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls().splitlines()
        i = next(k for k, line in enumerate(c) if line.startswith("qm reboot"))
        self.assertTrue(c[i + 1].startswith("qm agent") and c[i + 1].endswith("ping"), c[i:i + 2])

    def test_unreadable_state_builds_nothing(self):
        os.makedirs(os.path.dirname(pk.STATE), exist_ok=True)
        with open(pk.STATE, "w", encoding="utf-8") as f:
            f.write("{trunc")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("unreadable", self.posts[-1][1])
        self.assertNotIn("qm create", self.calls())

    def test_stopped_by_systemd_cleans_up_records_and_alerts(self):
        self.node(sigterm_on="systemd-analyze verify")
        before = signal.getsignal(signal.SIGTERM)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertEqual(self.node()["vms"], {}, "instances destroyed")
        self.assertEqual(os.listdir(os.path.join(self.d, "import_dir")), [VM_PARENT["file"]], "only the parent")
        self.assertIn("failed at stopped", self.posts[-1][1])
        self.assertEqual(self.state()["hello"]["failed"]["stage"], "stopped signal 15")
        self.assertIs(signal.getsignal(signal.SIGTERM), before, "the handler is put back")

    def due_for_its_age(self):
        """hello built once, longer ago than its maxAgeDays, so it's due with inputs that never change. Returns that
        record."""
        rec = {"recipe": self.tree["pipelines"]["hello"]["recipe"], "build": 1, "image": "img-hello-1.0.0-1",
               "sources": {s: v["version"] for s, v in SRCS.items()},
               "built": "2026-08-01T03:00Z"}
        os.makedirs(os.path.dirname(pk.STATE), exist_ok=True)
        pk.write_json(pk.STATE, {"hello": rec})
        self.assertEqual(self.decision(), "build")
        return rec

    def decision(self):
        """What the daily run would do with hello now."""
        return pk.plan(self.tree, pk.load_state(pk.STATE), SRCS, NOW, ("hello",))[0][1]

    def test_a_node_shutdown_mid_build_isnt_recorded_and_the_next_run_builds_it(self):
        """The runner restarts while a build that's due only for its age runs: nothing is wrong with its inputs, so
        it stays due. The same if systemd no longer answers (""): it can't be told from a shutdown."""
        for system in ("stopping", ""):
            with self.subTest(system=system):
                rec = self.due_for_its_age()
                self.node(system=system, sigterm_on="systemd-analyze verify")
                rc, out = self.run_it()
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.node()["vms"], {}, "instances destroyed")
                self.assertEqual(self.state()["hello"], rec, "no failure recorded")
                self.assertEqual(self.decision(), "build", "still due")
                alert, text = self.posts[-1]
                self.assertTrue(alert)
                self.assertIn("image pipeline hello failed at stopped (signal 15)", text)
                self.assertIn(f"{LOCAL} is shutting down", text)
                self.assertIn("Retries at the next run if it's due", text)
                self.assertNotIn("when an input changes", text)

    def test_a_time_limit_mid_build_is_recorded(self):
        """The unit's time limit, or `systemctl stop`, on a node that stays up: the same build would only be stopped
        again, so it waits for a new input."""
        for system in ("running", "degraded"):
            with self.subTest(system=system):
                self.due_for_its_age()
                self.node(system=system, sigterm_on="systemd-analyze verify")
                rc, out = self.run_it()
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.state()["hello"]["failed"]["stage"], "stopped signal 15")
                self.assertEqual(self.decision(), "failed")
                self.assertIn("Retries when an input changes", self.posts[-1][1])
                self.assertNotIn("is shutting down", self.posts[-1][1])

    def test_the_runners_shutdown_while_it_builds_on_another_node_isnt_recorded(self):
        self.on_other(system="stopping", sigterm_on="systemd-analyze verify")
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertRegex(self.calls(), rf"root@{OTHER} timeout .* qm create", "built there")
        self.assertNotIn("failed", self.state().get("hello", {}))
        self.assertIn(f"{LOCAL} is shutting down", self.posts[-1][1])

    def test_a_shutdown_during_a_retry_by_hand_keeps_the_failure_it_retried(self):
        self.node(fail=[f"build|> '{PAGE}'"])
        self.run_it()
        failed = self.state()["hello"]["failed"]
        self.node(fail=[], system="stopping", sigterm_on="systemd-analyze verify")
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("failed at stopped", self.posts[-1][1])
        self.assertEqual(self.state()["hello"]["failed"], failed, "that one was of its inputs")

    def test_a_stop_while_a_failed_build_is_cleaned_up_waits_for_it_and_ends_the_run(self):
        self.node(fail=[f"build|> '{PAGE}'"])
        with self.stop_at(" destroy 99"):   # the failed build instance's
            rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertEqual(self.node()["vms"], {}, "the destroy ran to its end")
        text = self.posts[-1][1]
        self.assertIn("image pipeline hello failed at stopped (signal 15)", text)
        self.assertIn(". And exit ", text, "the build's own failure too")
        self.assertIn("Retries when an input changes", text, "as recorded")
        self.assertTrue(self.state()["hello"]["failed"]["stage"].startswith("build "), "the failure, not the stop")

    def test_a_bug_that_ended_the_build_isnt_hidden_by_a_stop_in_its_cleanup(self):
        with self.stop_at(" destroy 99"), mock.patch.object(pk, "run_phase", mock.Mock(side_effect=TypeError("bug"))), \
                self.assertRaisesRegex(TypeError, "bug"):
            self.run_it()
        self.assertEqual(self.node()["vms"], {}, "the destroy ran to its end")
        self.assertIn("image pipeline hello errored on", self.posts[-1][1])

    def test_a_stop_just_after_a_good_build_is_recorded_keeps_it(self):
        real = pk.Log.line

        def line(log, text):
            if "built and tested in" in text:
                stop()
            return real(log, text)
        with self.stop_at() as stop, mock.patch.object(pk.Log, "line", line), \
                mock.patch.object(pk, "distribute") as distribute:
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        distribute.assert_not_called()
        self.assertEqual(self.state()["hello"]["image"], "img-hello-1.0.0-1")
        self.assertNotIn("failed", self.state()["hello"])
        self.assertIn("systemd stopped the run", self.posts[-1][1])

    def test_a_stop_while_a_good_build_is_cleaned_up_keeps_the_image_and_goes_no_further(self):
        self.on_other()
        with self.stop_at(f"rm -rf {self.d}/staging/run_"), \
                mock.patch.object(pk, "distribute") as distribute, mock.patch.object(pk, "refresh_all") as refresh:
            self.tree["launch-templates"]["hello"]["enabled"] = True   # a guest the build would have refreshed
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        distribute.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(self.state()["hello"]["image"], "img-hello-1.0.0-1", "recorded: not built again")
        self.assertNotIn("failed", self.state()["hello"])
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, "img-hello-1.0.0-1.qcow2")), "published")
        self.assertIn("img-hello-1.0.0-1 built and tested", self.posts[-2][1])
        self.assertIn("not copied to every node", self.posts[-1][1])
        self.assertIn("systemd stopped the run", self.posts[-1][1])

    def test_agent_never_answering_fails_boot_and_cleans_up(self):
        self.node(agent_dead=True)
        self.patch("AGENT_WAIT", 0)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at boot", self.posts[-1][1])
        self.assertEqual(self.node()["vms"], {})

    def test_the_agent_wait_lasts_until_guest_exec_runs(self):
        """A ping alone isn't the agent up: an EL agent answers it while it still refuses guest-exec, then
        restarts (EL_AGENT). wait_agent probes with `true` until guest-exec runs it, so the build's first real exec
        comes after."""
        with mock.patch.object(pk.time, "sleep", lambda s: None):
            self.node(refuse={"9900": {"guest-exec": 2}}, exec_down={"9900": 1})
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual(st["refused"], ["9900 guest-exec", "9900 guest-exec"])
        self.assertEqual(st["probes"][:2], ["9900"] * 2, "after the two refused: one with the agent gone, then it ran")
        self.assertEqual(st["execs"][0], {"exited": 1, "exitcode": 0, "out-data": "", "err-data": ""},
                         "the first exec that ran was the probe, before any of the build's scripts")
        self.assertTrue(st["scripts"])

    def test_the_agent_wait_lasts_until_cloud_init_has_finished(self):
        """cloud-init's package stage can upgrade the guest agent, and EL's agent package restarts the agent then,
        taking whatever it runs with it: wait_agent waits until cloud-init has finished (CLOUD_INIT_DONE), trying
        again while it's still running and when the restart takes the probe, so the build's first step comes after
        (https://github.com/sethkor/pvebakery/issues/115)."""
        with mock.patch.object(pk.time, "sleep", lambda s: None):
            self.node(cloud_init={"9900": ["running", "restart", "running"]})
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual(st["cloud_init_probes"][:4], ["9900"] * 4, "running, lost to the restart, running, finished")
        self.assertEqual(st["probes"][:4], ["9900"] * 4, "guest-exec checked again before each")
        c = self.calls()
        first = c.index("/9900/agent/exec --command bash")   # the build's first step
        self.assertEqual(c[:first].count("/9900/agent/exec --command sh"), 4, "every cloud-init probe before it")

    def test_cloud_init_still_running_at_the_deadline_fails_the_boot_saying_so(self):
        self.node(cloud_init={"9900": ["running"]})
        self.patch("AGENT_WAIT", 0)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("cloud-init still running after 0 s", self.posts[-1][1])
        self.assertNotIn("SELinux", self.posts[-1][1], "not the agent's own failure")
        self.assertEqual(self.node()["vms"], {})

    def test_an_agent_that_pings_but_never_runs_a_command_fails_the_boot(self):
        self.node(refuse={"9900": {"guest-exec": -1}})
        self.patch("AGENT_WAIT", 0)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("guest agent not running commands after 0 s", self.posts[-1][1])
        self.assertEqual(self.node()["vms"], {})

    def test_leftovers_are_destroyed_only_if_tagged(self):
        self.node(vms={"9900": {"name": "bake-hello-1-build", "tags": "pvebakery-build", "status": "running",
                                "scsi0": "x"}},
                  others=[{"type": "qemu", "vmid": 9901, "node": "elsewhere", "tags": "", "name": "not-ours"}])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertIn("qm destroy 9900", c)
        self.assertNotIn("qm destroy 9901", c)
        self.assertNotIn("qm create 9901", c, "a VMID in use isn't taken")

    def test_destroy_refuses_an_untagged_vm(self):
        self.node(others=[{"type": "qemu", "vmid": 9905, "node": "x", "tags": "prod"}])
        with self.assertRaises(RuntimeError):
            pk.destroy_vm("node4", 9905, pk.Log(os.path.join(self.d, "logs", "x")))
        self.assertNotIn("qm destroy", self.calls())

    def test_one_run_at_a_time(self):
        self.hold_lock()
        with mock.patch.object(pk, "LOCK_WAIT", 0):
            rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("still locked after 0 s", out)
        self.assertNotIn("qm create", self.calls())

    def test_a_build_that_gives_up_on_the_lock_says_so_without_alerting(self):
        self.hold_lock("build hello-ct")
        with mock.patch.object(pk, "LOCK_WAIT", 0):
            self.run_it()
        self.assertEqual(len(self.posts), 1, self.posts)
        alert, text = self.posts[0]
        self.assertFalse(alert, "a notice: the next run retries")
        self.assertIn("pipeline hello not started", text)
        self.assertIn("by build hello-ct since 2026-10-15T23:05Z", text,
                      "names the holder, with the date (not today), UTC")
        self.assertNotIn("hello", self.state() if os.path.exists(pk.STATE) else {}, "nothing recorded")

    def test_a_stop_after_the_mark_clears_it(self):
        real = pk.mark_job

        def mark_then_stopped(*a):
            real(*a)
            pk.stopped(signal.SIGTERM, None)
        self.patch("mark_job", mark_then_stopped)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("pipeline hello not started", self.posts[-1][1])
        self.assertFalse(os.path.exists(os.path.join(pk.CLUSTER_LIB, "run.json")), "never left to block other nodes")

    def test_another_nodes_mark_doesnt_name_this_nodes_holder(self):
        self.hold_lock()
        pk.write_json(os.path.join(pk.CLUSTER_LIB, "run.json"),
                      {"node": "node3", "pid": 1, "what": "build hello-ct", "started": 0})
        self.assertEqual(pk.lock_holder(), "an unmarked job")

    def test_an_unmarked_holder_is_said_as_such(self):
        os.makedirs(pk.LIB, exist_ok=True)
        with open(os.path.join(pk.LIB, "run.lock"), "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(pk, "LOCK_WAIT", 0):
                self.run_it()
        self.assertIn("by an unmarked job", self.posts[-1][1])

    def test_a_stop_while_waiting_for_the_lock_is_not_started_not_a_failure(self):
        self.hold_lock("build hello-ct")
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(pk.time, "sleep", lambda s: signal.raise_signal(signal.SIGTERM)):
            rc, out = self.run_it()   # no traceback: run_it would raise
        self.assertEqual(rc, 1)
        self.assertIn("systemd stopped it while it waited for its lock", out)
        self.assertEqual([(a, "not started" in t) for a, t in self.posts], [(False, True)], "a notice, once")
        self.assertNotIn("hello", self.state() if os.path.exists(pk.STATE) else {}, "not recorded as failed")
        self.assertIs(signal.getsignal(signal.SIGTERM), before, "the handler is put back")

    def test_a_stop_after_the_build_returns_is_said_not_raised(self):
        real = pk.build_locked

        def then_stopped(*a):
            real(*a)
            pk.stopped(signal.SIGTERM, None)   # as systemd's stop landing between build() and distribute
        self.patch("build_locked", then_stopped)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("outside the build steps", self.posts[-1][1])
        self.assertIn(f"the newest run.log under {pk.LOGS}/hello", self.posts[-1][1])
        self.assertTrue(self.posts[-1][0], "an alert, as a build's own stop")
        self.assertNotIn("failed", self.state()["hello"], "the build it published isn't recorded as failed")
        self.assertFalse(os.path.exists(os.path.join(pk.CLUSTER_LIB, "run.json")), "run.json cleared")

    def test_disabled_pipeline_refused(self):
        self.tree["pipelines"]["hello"] = {**self.tree["pipelines"]["hello"], "enabled": False}
        self.assertEqual(self.run_it()[0], 1)
        self.assertEqual(self.calls(), "")

    def test_the_deploys_due_list_honours_a_back_off(self):
        """`run --due` reads backoff.json too, not only plan() given load_state."""
        root, src = self.due_root()
        os.makedirs(os.path.dirname(pk.STATE), exist_ok=True)
        with open(pk.backoff_path(pk.STATE), "w", encoding="utf-8") as f:
            json.dump({"hello": {"at": "2026-10-16T09:00", "stage": "setup free space"}}, f)
        self.assertEqual(self.due(root, src, "2026-10-16T14:59"), (0, ""), "backing off: not started")
        self.assertEqual(self.due(root, src, "2026-10-16T15:00"), (0, "hello\n"), "due again after 6 h")

    def test_a_back_off_thats_over_leaves_the_file(self):
        self.node(avail=5 * 2**30)
        self.run_it()   # at NOW: backed off until 18:00
        self.assertIn("hello", self.backoffs())
        state = pk.load_state(pk.STATE)
        pk.save_state(pk.STATE, state, NOW + datetime.timedelta(hours=5, minutes=59))
        self.assertIn("hello", self.backoffs(), "not over yet: kept")
        pk.save_state(pk.STATE, state, NOW + datetime.timedelta(hours=6))
        self.assertEqual(self.backoffs(), {}, "over: dropped from backoff.json")

    def test_due_lists_only_what_should_build(self):
        root, src = self.due_root()
        self.assertEqual(self.due(root, src, "2026-10-16T12:00"), (0, "hello\n"))
        self.tree = pk.check_all(root)   # `run --due` reads the tree as it is: build what it would build
        for lt in self.tree["launch-templates"].values():
            lt["enabled"] = False   # only the build: no guest to launch
        self.run_it()
        self.assertEqual(self.due(root, src, "2026-10-16T12:00"), (0, ""), "built and up to date: nothing due")

    def test_image_goes_to_every_online_node_with_its_hash_checked(self):
        self.node(nodes={LOCAL: "online", "node3": "online", "node4": "offline"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        img = "img-hello-1.0.0-1.qcow2"
        with open(os.path.join(self.d, "import_dir", img), "rb") as a, \
                open(os.path.join(self.remote("node3"), img), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertFalse(os.path.exists(self.remote("node4")), "offline node skipped")
        ssh = "\n".join(self.node()["ssh"])
        self.assertIn("sha512sum", ssh)
        alert, text = self.posts[-1]
        self.assertFalse(alert)
        self.assertIn(f"; on {LOCAL}, node3", text)
        self.assertIn("2 CVEs with a fix (1 high)", text)
        with open(os.path.join(self.d, "cluster", "hello.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["current"]["image"], "img-hello-1.0.0-1")

    def test_a_copy_with_the_wrong_hash_is_removed_and_alerts(self):
        self.node(nodes={LOCAL: "online", "node3": "online", "bad": "online"}, corrupt=["bad"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, "the image is built and published; distribution failing is its own alert")
        self.assertEqual(os.listdir(self.remote("bad")), [], "no .part and no bad copy left")
        self.assertTrue(os.listdir(self.remote("node3")))
        self.assertTrue(self.posts[-1][0])
        self.assertIn("not copied to every node", self.posts[-1][1])
        self.assertIn("sha512", self.posts[-1][1])

    def test_a_copy_that_breaks_partway_leaves_no_part_and_the_node_isnt_listed(self):
        self.node(nodes={LOCAL: "online", "node3": "online", "bad": "online"}, cat_fail=["bad"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(os.listdir(self.remote("bad")), [], "the half-written .part removed")
        self.assertIn("rm -f", "\n".join(x for x in self.node()["ssh"] if x.startswith("bad ")))
        good = f"{LOCAL}, node3"
        self.assertIn(f"pvebakery: img-hello-1.0.0-1 on {good} (bad failed)", out)
        ok = [t for a, t in self.posts if "built and tested" in t][-1]
        self.assertIn(f"; on {good} (bad failed)", ok, "the notice names only the nodes that have it")

    def test_the_builds_distribution_is_in_its_run_log(self):
        self.node(nodes={LOCAL: "online", "node3": "online"})
        self.assertEqual(self.run_it()[0], 0)
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            logs = json.load(f)["logs"]
        with open(os.path.join(logs, "run.log"), encoding="utf-8") as f:
            run_log = f.read()
        self.assertIn("distribute: img-hello-1.0.0-1.qcow2 copied to node3, sha512 checked", run_log)
        self.assertIn("pvebakery: img-hello-1.0.0-1 on ", run_log)

    def test_baselines_no_image_wants_are_still_removed_from_other_nodes(self):
        bdir = os.path.join(self.d, "nodes", "node3", "lib", "baselines")
        os.makedirs(bdir)
        stale = os.path.join(bdir, "img-old-1.0.0-1.files.gz")
        open(stale, "w").close()
        self.node(nodes={LOCAL: "online", "node3": "online"})
        pk.sync_baselines("node3", LOCAL, {}, print, running=set(), manifests={})
        self.assertFalse(os.path.exists(stale), "nothing wanted: the clean-up still runs")
        open(stale, "w").close()
        pk.sync_baselines("node3", LOCAL, {}, print, running=None, manifests={})
        self.assertTrue(os.path.exists(stale), "the guests unread (None): nothing removed")

    def test_a_copy_gets_only_whats_left_of_the_budget(self):
        now = time.monotonic()
        self.assertEqual(pk.copy_time(None), pk.COPY_TIMEOUT)
        self.assertLessEqual(pk.copy_time(now + 100), 100)
        self.assertEqual(pk.copy_time(now - 50), pk.COPY_FLOOR, "past it: the floor, not a negative timeout")
        self.assertEqual(pk.copy_time(now + 10 * pk.COPY_TIMEOUT), pk.COPY_TIMEOUT)

    def test_a_refresh_distributes_at_its_end_holding_the_lock(self):
        seen = []

        def dist(tree, log=print):
            with open(os.path.join(pk.LIB, "run.lock"), encoding="utf-8") as lock:   # still held: distribute waits
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append("distribute")
            return 0
        with mock.patch.object(pk, "refresh_all", lambda *a, **k: seen.append("refresh") or 0), \
                mock.patch.object(pk, "distribute", dist), mock.patch.object(pk, "check_all", lambda root: self.tree), \
                redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(pk.main(["refresh"]), 0)
        self.assertEqual(seen, ["refresh", "distribute"])
        with mock.patch.object(pk, "refresh_all", lambda *a, **k: 0), mock.patch.object(pk, "distribute",
                lambda tree, log=print: 2), mock.patch.object(pk, "check_all", lambda root: self.tree), \
                redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.assertEqual(pk.main(["refresh"]), 1, "a failed node fails the refresh's run too")
        self.assertIn("refresh: distribute: 2 node(s) failed", err.getvalue())

    def test_lifecycle_keeps_three_per_recipe_and_three_parents(self):
        del self.tree["distribution"]["keep-two"]   # its keep: 2 (the smallest lifecycle.keep is the one used)
        r = self.remote("node3")
        os.makedirs(r)
        for f in ["img-hello-0.9.0-1.qcow2", "img-hello-1.0.0-2.qcow2", "img-hello-1.0.0-3.qcow2",
                  "img-hello-1.0.0-4.qcow2", "debian-13-genericcloud-amd64-20260901-2500.qcow2",
                  "debian-13-genericcloud-amd64-20260915-2550.qcow2",
                  "debian-13-genericcloud-amd64-20261001-2618.qcow2",
                  "debian-13-genericcloud-amd64-20261015-2632.qcow2", "someone-elses.qcow2"]:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        left = sorted(os.listdir(r))
        self.assertEqual(left, ["debian-13-genericcloud-amd64-20260915-2550.qcow2",
                                "debian-13-genericcloud-amd64-20261001-2618.qcow2",
                                "debian-13-genericcloud-amd64-20261015-2632.qcow2",
                                "img-hello-1.0.0-2.qcow2", "img-hello-1.0.0-3.qcow2",
                                "img-hello-1.0.0-4.qcow2", "someone-elses.qcow2"])

    def test_a_parent_no_recipe_names_keeps_no_build_cache_recorded(self):
        """A built-in parent no recipe names (any version, enabled or not) loses every build cache() recorded (its
        record, parents.json, lists them), on the runner and on the other nodes, the newest too; a parent still named
        keeps its newest `keep`. A file of the same name the record doesn't list (a template downloaded by hand) is
        only trimmed to `keep`, as before; with no record, nothing more than that goes."""
        for vs in self.tree["recipes"].values():   # no recipe names Debian's cloud image any more
            for r in vs.values():
                if r["parent"] == "debian-13-genericcloud":
                    r["parent"] = "ubuntu-24.04-server-cloudimg"
        self.assertNotIn("debian-13-genericcloud", pk.named_parents(self.tree))
        self.assertIn("ubuntu-24.04-server-cloudimg", pk.named_parents(self.tree))
        r = self.remote("node3")
        os.makedirs(r)
        debian = [f"debian-13-genericcloud-amd64-202610{d:02d}-2600.qcow2" for d in (1, 2, 3)]
        by_hand = "debian-13-genericcloud-amd64-20261104-2600.qcow2"   # the newest, not in the record
        ubuntu = [f"ubuntu-24.04-server-cloudimg-amd64-202610{d:02d}.qcow2" for d in (1, 2, 3)]

        def lay_out():
            for f in [*debian, by_hand, *ubuntu, "someone-elses.qcow2"]:
                with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                    fh.write("x")
            for f in debian:   # and the runner's own
                with open(os.path.join(pk.IMPORT_DIR, f), "w", encoding="utf-8") as fh:
                    fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        record = os.path.join(self.d, "parents.json")
        self.patch("PARENTS_RECORD", record)

        lay_out()   # no record yet: trimmed to keep-two's 2, as before
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(f for f in os.listdir(r) if f.startswith("debian-")), [debian[2], by_hand])

        with open(record, "w", encoding="utf-8") as f:
            json.dump({"debian-13-genericcloud": {"newest": "20261003-2600", "builds": {
                d.split("-amd64-")[1].removesuffix(".qcow2"): {"file": d, "nodes": {}} for d in debian}}}, f)
        lay_out()
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(os.listdir(r)), sorted([by_hand, *ubuntu[1:], "someone-elses.qcow2"]),
                         "every Debian build cache() recorded goes; one it never recorded stays")
        self.assertFalse([f for f in os.listdir(pk.IMPORT_DIR) if f in debian], "the runner's too")
        self.assertIn(f"lifecycle: {debian[2]} deleted on node3", out)

    def test_a_container_parent_lives_in_vztmpl_whatever_its_compression(self):
        """A container parent is a .tar.zst or Proxmox's .tar.xz (AlmaLinux's): both are in vztmpl, so the lifecycle
        prunes them there, not in import, where removing one would fail on the runner and miss it on the others."""
        self.assertEqual(pk.image_dir("almalinux-10-default_20250930_amd64.tar.xz"), pk.VZTMPL_DIR)
        self.assertEqual(pk.image_dir("debian-13-standard_13.1-2_amd64.tar.zst"), pk.VZTMPL_DIR)
        self.assertEqual(pk.image_dir("AlmaLinux-10-GenericCloud-10.1-20251125.0.x86_64.qcow2"), pk.IMPORT_DIR)

    def node3_with_old_builds(self):
        """node3 holding hello's builds 0.9.0-1 and 1.0.0-2 to -6 (no manifests: newest by build number)."""
        r = self.remote("node3")
        os.makedirs(r)
        for f in ["img-hello-0.9.0-1.qcow2", *(f"img-hello-1.0.0-{n}.qcow2" for n in range(2, 7))]:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        return r

    def test_an_image_a_guest_still_runs_is_never_pruned(self):
        """The lifecycle keeps the newest `keep`, and also any older build a guest's note says it runs (a refresh held
        after a failure, a template moved to another recipe); a build no guest runs goes as before."""
        r = self.node3_with_old_builds()   # keep-two's keep: 2
        out = []
        with mock.patch.object(pk, "running_images", lambda: {"img-hello-0.9.0-1"}):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(f for f in os.listdir(r) if f.startswith("img-hello-")),
                         ["img-hello-0.9.0-1.qcow2", "img-hello-1.0.0-5.qcow2", "img-hello-1.0.0-6.qcow2"])
        self.assertIn("lifecycle: img-hello-0.9.0-1.qcow2 kept on node3: a guest still runs it", out)
        with mock.patch.object(pk, "running_images", lambda: set()):   # the guest moved on: it goes now
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertNotIn("img-hello-0.9.0-1.qcow2", os.listdir(r))

    def test_guests_that_cant_be_read_prune_no_image(self):
        """running_images() None (a guest's node offline, pvesh failing): no recipe image beyond `keep` is pruned,
        since any of them may be one a guest runs; parents still are."""
        r = self.node3_with_old_builds()   # keep-two's keep: 2
        parents = [f"debian-13-genericcloud-amd64-202610{d:02d}-2600.qcow2" for d in (1, 2, 3)]
        for f in parents:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        out = []
        with mock.patch.object(pk, "running_images", lambda: None):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(len([f for f in os.listdir(r) if f.startswith("img-hello-")]), 6, "none pruned")
        self.assertIn("lifecycle: node3: 4 image(s) beyond the newest lifecycle.keep kept: the guests' images can't be "
                      "read", out)
        self.assertEqual(sorted(f for f in os.listdir(r) if f.startswith("debian-")), parents[1:],
                         "the oldest parent goes")

    def test_a_held_prune_alerts_once_a_day(self):
        """While the guests can't be read: one ⚠️ a day naming each node's held count, on top of the log lines."""
        self.node3_with_old_builds()   # keep-two's keep: 2; 4 held on node3
        posted = []
        with mock.patch.object(pk, "running_images", lambda: None), \
                mock.patch.object(pk, "slack", lambda text, alert: posted.append((text, alert)) or True), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            for _ in range(2):
                self.assertEqual(pk.distribute(self.tree, log=[].append), 0)
            self.assertEqual(len(posted), 1, posted)
            self.assertTrue(posted[0][1], "an alert")
            self.assertIn("lifecycle: 4 image(s) beyond the newest lifecycle.keep kept on node3 (4)", posted[0][0])
            day2 = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
            pk.held_warning({"node3": 4}, [].append, now=day2)
            self.assertEqual(len(posted), 2, "the next day, again")
        with mock.patch.object(pk, "running_images", lambda: set()), \
                mock.patch.object(pk, "slack", lambda text, alert: posted.append((text, alert)) or True):
            self.assertEqual(pk.distribute(self.tree, log=[].append), 0)
        self.assertEqual(len(posted), 2, "read again: nothing held, no alert")

    def test_a_build_makes_room_once_per_node_for_its_largest_need(self):
        calls = []
        with mock.patch.object(pk, "make_room", lambda n, gib, log, pinned: calls.append((n, gib)) or 0):
            self.run_it()
        nodes = [n for n, _ in calls]
        self.assertTrue(nodes and len(nodes) == len(set(nodes)), f"once per node: {calls}")
        disk = self.tree["recipes"]["hello"]["1.0.0"]["rootDiskGiB"]
        self.assertIn(pk.MIN_FREE_GIB + 2 * disk, [g for _, g in calls], "the build node's need: the larger")

    def test_a_builds_parent_download_trusts_the_space_checks_estimate(self):
        """ZFS may not show the room the build's space check made yet: the download uses that check's estimate, and
        doesn't empty the bin again; on its own (cache) it makes room itself."""
        src = {"file": "debian-13-genericcloud-amd64-20261201-2700.qcow2", "url": "https://example.org/x.qcow2",
               "sha512": "x", "sha256": "x"}
        ran = []
        with mock.patch.object(pk, "cached_files", lambda n, c: set()), \
                mock.patch.object(pk, "download_running", lambda n, f: False), \
                mock.patch.object(pk, "free_gib", lambda n: 1), \
                mock.patch.object(pk, "run_task", lambda *a, **k: ran.append(a)), \
                mock.patch.object(pk, "make_room", lambda *a: self.fail("the build's check made room already")):
            with self.assertRaisesRegex(RuntimeError, "not in .* after the download"):   # past the space check
                pk.cache_parent("debian-13-genericcloud", src, LOCAL, 60, freed=pk.MIN_FREE_GIB + 5)
        self.assertEqual(len(ran), 1, "downloaded")
        with mock.patch.object(pk, "cached_files", lambda n, c: set()), \
                mock.patch.object(pk, "download_running", lambda n, f: False), \
                mock.patch.object(pk, "free_gib", lambda n: 1), \
                mock.patch.object(pk, "make_room", lambda *a: 0):
            with self.assertRaisesRegex(RuntimeError, "only 1.0 GiB free"):
                pk.cache_parent("debian-13-genericcloud", src, LOCAL, 60)

    def test_keep_defaults_to_five(self):
        """No distribution file sets lifecycle.keep: each node keeps the newest 5 (DEFAULT_KEEP)."""
        for d in self.tree["distribution"].values():
            d.pop("lifecycle", None)
        r = self.node3_with_old_builds()
        out = []
        self.assertEqual(pk.lifecycle_keep(self.tree), 5)
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(f for f in os.listdir(r) if f.startswith("img-hello-")),
                         [f"img-hello-1.0.0-{n}.qcow2" for n in range(2, 7)])

    def test_the_smallest_keep_set_wins_over_the_default(self):
        self.tree["distribution"]["keep-two"].pop("lifecycle")   # sets none: every-node's 3 applies, not 5
        self.assertEqual(pk.lifecycle_keep(self.tree), 3)
        self.tree["distribution"]["keep-two"]["lifecycle"] = {}   # a lifecycle without keep: the same
        self.assertEqual(pk.lifecycle_keep(self.tree), 3)
        self.tree["distribution"] = {}
        self.assertEqual(pk.lifecycle_keep(self.tree), 5)

    def test_a_pipelines_own_keep_is_its_recipes_only(self):
        """pipelines/<name>.yml's lifecycle.keep: more or fewer than the distribution files' smallest, for that
        recipe's images alone; the parents and the other recipes go by the distribution files'."""
        r = self.node3_with_old_builds()   # hello's 0.9.0-1, 1.0.0-2 to -6; keep-two's keep: 2
        others = [f"img-hello-files-1.0.0-{n}.qcow2" for n in range(1, 5)]
        parents = [f"debian-13-genericcloud-amd64-202610{d:02d}-2600.qcow2" for d in (1, 2, 3)]
        for f in others + parents:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")

        def left(prefix):
            return sorted(f for f in os.listdir(r) if f.startswith(prefix))
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 4}
        self.assertEqual((pk.recipe_keep(self.tree, "hello"), pk.recipe_keep(self.tree, "hello-files")), (4, 2))
        self.distribute_quietly()
        self.assertEqual(left("img-hello-1.0.0-"), [f"img-hello-1.0.0-{n}.qcow2" for n in range(3, 7)])
        self.assertEqual(left("img-hello-files-"), others[2:])
        self.assertEqual(left("debian-"), parents[1:])
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 1}
        self.distribute_quietly()
        self.assertEqual(left("img-hello-1.0.0-"), ["img-hello-1.0.0-6.qcow2"])
        self.assertEqual((left("img-hello-files-"), left("debian-")), (others[2:], parents[1:]))
        self.tree["pipelines"]["hello"]["lifecycle"] = {}   # without keep: the distribution files'
        self.assertEqual(pk.recipe_keep(self.tree, "hello"), 2)

    def test_keep_zero_clears_the_images_already_there_but_one_a_guest_runs(self):
        r = self.node3_with_old_builds()
        here = self.old_hello_here()
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 0}
        with mock.patch.object(pk, "running_images", lambda: {"img-hello-0.9.0-1"}):
            self.assertEqual(pk.distribute(self.tree, log=[].append), 0)
        self.assertEqual([f for f in os.listdir(r) if f.startswith("img-hello-")], ["img-hello-0.9.0-1.qcow2"])
        self.assertEqual([f for f in os.listdir(pk.IMPORT_DIR) if f.startswith("img-hello-")], [])
        self.assertEqual(self.binned(), here, "the runner's go through the recycle bin, as any pruned image")

    def test_keep_zero_builds_and_tests_but_publishes_nothing(self):
        """The image is tested and gone; its manifest stays, as the build's record: the next build's number, the age
        and the security fixes go by it."""
        self.node(nodes={LOCAL: "online", "node3": "online"})
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 0}
        self.tree["launch-templates"] = {}
        for n in (1, 2):
            rc, out = self.run_it()
            self.assertEqual(rc, 0, out)
            self.assertIn(f"pipeline hello: img-hello-1.0.0-{n} built and tested in ", out)
            self.assertIn("not published (lifecycle.keep 0)", out)
            alert, text = self.posts[-1]
            self.assertFalse(alert)
            self.assertIn("; not published (lifecycle.keep 0)", text)
            self.assertEqual(self.state()["hello"]["build"], n)
        self.assertEqual(len(self.scripts("test")), 4, "each build's test phase and CVE scan ran")
        self.assertEqual(os.listdir(pk.IMPORT_DIR), [VM_PARENT["file"]], "no image here")
        r = self.remote("node3")
        self.assertEqual([f for f in (os.listdir(r) if os.path.isdir(r) else []) if f.startswith("img-")], [])
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "nor in staging")
        self.assertFalse(os.path.exists(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-2.files.gz")))
        m = pk.newest_manifests(self.tree)["hello"][0]
        self.assertEqual((m["image"], m["published"]), ("img-hello-1.0.0-2", False))
        self.assertEqual(m["packages"], ["base-files 13.8", "bash 5.2.37-2"])
        self.assertFalse({"sha512", "size", "baseline"} & set(m))
        with self.assertRaisesRegex(RuntimeError, "no manifest of a published image"):
            pk.verify_image(LOCAL, m["file"])

    def test_a_keep_zero_build_on_another_node_stays_there(self):
        """Built on the infrastructure's preferred node: never fetched to the runner, and deleted there."""
        self.on_other()
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 0}
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        staging = os.path.join(os.path.dirname(pk.IMPORT_DIR), "staging")
        c = self.calls()
        self.assertIn(f"root@{OTHER} qemu-img convert", c, "exported there")
        self.assertNotIn(f"root@{OTHER} cat {staging}", c, "not fetched")
        self.assertIn(f"rm -rf {staging}/run_", c, "deleted there")
        self.assertEqual(os.listdir(pk.IMPORT_DIR), [VM_PARENT["file"]])

    def test_a_recipe_that_publishes_again_is_due_and_its_guests_wait(self):
        """keep 2, then 0, then 2: the older images are pruned, so nothing is offered to a guest until the next
        build, which is due at once."""
        lt = {"recipe": "hello"}
        record = os.path.join(self.d, "cluster", "hello.json")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(record))
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 0}
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(os.listdir(pk.IMPORT_DIR), [VM_PARENT["file"]], "the published one pruned")
        self.assertFalse(os.path.exists(record), "no current image to name")
        self.assertEqual(pk.plan(self.tree, self.state(), SRCS, NOW)[0][1], "up to date")
        self.tree["pipelines"]["hello"]["lifecycle"] = {"keep": 2}
        self.assertIsNone(pk.target_image(self.tree, lt))
        (_, decision, reasons), = pk.plan(self.tree, self.state(), SRCS, NOW)
        self.assertEqual((decision, reasons), ("build", ["last build not published (lifecycle.keep was 0)"]))
        self.assertFalse([x for x in self.distribute_quietly() if "img-hello-1.0.0-1 on " in x])
        self.assertFalse(os.path.exists(record), "nor recorded as current")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(pk.target_image(self.tree, lt), "img-hello-1.0.0-3.qcow2")
        self.assertIn("img-hello-1.0.0-3.qcow2", os.listdir(pk.IMPORT_DIR))
        self.assertTrue(os.path.exists(record))

    # ---- the recycle bin
    def old_hello_here(self, n=4):
        """The runner holding img-hello-1.0.0-1 … -<n> (keep-two's keep: 2), no guest running any; their names."""
        files = [f"img-hello-1.0.0-{b}.qcow2" for b in range(1, n + 1)]
        for f in files:
            with open(os.path.join(pk.IMPORT_DIR, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        return files

    def distribute_quietly(self):
        out = []
        with mock.patch.object(pk, "running_images", lambda: set()):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        return out

    def binned(self):
        return sorted(os.listdir(pk.BIN))

    def test_the_runner_moves_a_pruned_image_into_the_bin_and_other_nodes_delete(self):
        files = self.old_hello_here()
        r = self.remote("node3")
        os.makedirs(r)
        for f in files:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = self.distribute_quietly()
        self.assertEqual(self.binned(), files[:2])
        self.assertFalse(any(os.path.exists(os.path.join(pk.IMPORT_DIR, f)) for f in files[:2]))
        self.assertIn(f"lifecycle: {files[0]} moved to the recycle bin on {LOCAL}", out)
        self.assertEqual(sorted(os.listdir(r)), files[2:], "another node deletes its copy")
        self.assertIn(f"lifecycle: {files[0]} deleted on node3", out)

    def test_the_bin_keeps_an_image_7_days_by_default(self):
        files = self.old_hello_here()
        self.distribute_quietly()
        now = time.time()
        os.utime(os.path.join(pk.BIN, files[0]), (now - 8 * 86400,) * 2)
        os.utime(os.path.join(pk.BIN, files[1]), (now - 6 * 86400,) * 2)
        out = self.distribute_quietly()
        self.assertEqual(self.binned(), [files[1]], "8 days: gone; 6 days: kept")
        self.assertIn(f"lifecycle: {files[0]} deleted for good from the recycle bin on {LOCAL} (after 7 days)", out)

    def test_recycle_days_the_smallest_set_wins_and_0_turns_the_bin_off(self):
        self.tree["distribution"]["every-node"]["lifecycle"]["recycleDays"] = 3
        self.assertEqual(pk.days_of(self.tree), 3)
        self.tree["distribution"]["keep-two"]["lifecycle"]["recycleDays"] = 0
        files = self.old_hello_here()
        with open(os.path.join(pk.BIN, "img-hello-0.9.0-1.qcow2"), "w", encoding="utf-8") as fh:
            fh.write("binned before")
        self.distribute_quietly()
        self.assertEqual(self.binned(), [], "0: nothing binned, and the bin emptied")
        self.assertEqual(sorted(f for f in os.listdir(pk.IMPORT_DIR) if f.startswith("img-hello-")), files[2:])

    def test_pinning_an_image_in_the_bin_takes_it_out_and_copies_it(self):
        files = self.old_hello_here()
        mdir = os.path.join(pk.LIB, "images", "hello")
        os.makedirs(mdir)
        for b, f in enumerate(files, 1):   # manifests, built in order; never removed
            with open(os.path.join(mdir, f"1.0.0-{b}.json"), "w", encoding="utf-8") as fh:
                json.dump({"image": f[:-6], "file": f, "created": f"2026-10-0{b}T03:00",
                           "sha512": hashlib.sha512(b"x").hexdigest(), "size": 1}, fh)
        self.distribute_quietly()
        self.assertIn(files[0], self.binned())
        lt = next(n for n, d in self.tree["launch-templates"].items() if d["recipe"] == "hello")
        self.tree["launch-templates"][lt]["pin"] = files[0]
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = self.distribute_quietly()
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, files[0])))
        self.assertIn(files[0], os.listdir(self.remote("node3")), "out of the bin before `wanted`: copied too")
        self.assertEqual(self.binned(), [files[1]])
        self.assertIn(f"lifecycle: {files[0]} taken out of the recycle bin on {LOCAL} (a launch template pins it)", out)

    def test_a_refresh_takes_a_pinned_image_out_of_the_bin_first(self):
        files = self.old_hello_here()
        self.distribute_quietly()
        lt = next(n for n, d in self.tree["launch-templates"].items() if d["recipe"] == "hello")
        self.tree["launch-templates"][lt]["pin"] = files[0]
        seen = []
        with mock.patch.object(pk, "refresh_each", lambda *a, **k: seen.append(
                os.path.exists(os.path.join(pk.IMPORT_DIR, files[0]))) or 0):
            self.assertEqual(pk.refresh_all(self.tree, NOW, log_print=lambda *a, **k: None), 0)
        self.assertEqual(seen, [True], "back in storage before any guest is refreshed")
        self.assertNotIn(files[0], self.binned())

    def pinned_in_the_bin(self, sha512=True):
        """img-hello-1.0.0-1 in the bin and pinned, its manifest (with its sha512, unless not <sha512>) here."""
        files = self.old_hello_here()
        self.distribute_quietly()
        self.assertIn(files[0], self.binned())
        mdir = os.path.join(pk.LIB, "images", "hello")
        os.makedirs(mdir, exist_ok=True)
        if sha512:
            with open(os.path.join(mdir, "1.0.0-1.json"), "w", encoding="utf-8") as fh:
                json.dump({"image": files[0][:-6], "file": files[0], "created": "2026-10-01T03:00",
                           "sha512": hashlib.sha512(b"x").hexdigest(), "size": 1}, fh)
        lt = next(n for n, d in self.tree["launch-templates"].items() if d["recipe"] == "hello")
        self.tree["launch-templates"][lt]["pin"] = files[0]
        return files[0]

    def in_storage(self, f, text=None):
        """What STORAGE's <f> holds, written first if <text> is given."""
        path = os.path.join(pk.IMPORT_DIR, f)
        if text is not None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_a_pinned_image_that_couldnt_be_taken_out_isnt_expired(self):
        """https://github.com/sethkor/pvebakery/issues/316: a take-out that fails leaves the pinned image in the bin,
        past its days, and it may be the only copy there is."""
        f = self.pinned_in_the_bin()
        old = time.time() - 30 * 86400
        for x in self.binned():
            os.utime(os.path.join(pk.BIN, x), (old, old))

        def refuse(*a, **k):
            raise OSError(5, "Input/output error")
        self.patch("take_out", refuse)
        out = self.distribute_quietly()
        self.assertEqual(self.binned(), [f], "the pinned one kept; the other, as old, deleted")
        self.assertIn(f"lifecycle: {f} not taken out of the recycle bin on {LOCAL}: OSError: [Errno 5] Input/output "
                      "error", out)

    def test_a_bad_copy_in_storage_is_replaced_by_the_bins(self):
        f = self.pinned_in_the_bin()
        self.in_storage(f, "cut sh")
        out = self.distribute_quietly()
        self.assertEqual(self.in_storage(f), "x", "the file its manifest records, from the bin")
        self.assertNotIn(f, self.binned())
        self.assertIn(f"lifecycle: {f} taken out of the recycle bin on {LOCAL} (a launch template pins it)", out)

    def test_two_copies_that_differ_are_both_kept_when_no_manifest_says_which(self):
        f = self.pinned_in_the_bin(sha512=False)
        self.in_storage(f, "another")
        out = self.distribute_quietly()
        self.assertEqual(self.in_storage(f), "another")
        self.assertIn(f, self.binned(), "never deleted for a copy that isn't the same file")
        self.assertTrue(any(f"lifecycle: {f} left in the recycle bin on {LOCAL}" in x for x in out), out)
        self.distribute_quietly()
        warned = [t for _, t in self.posts if f"lifecycle: {f}, which a launch template pins" in t]
        self.assertEqual(len(warned), 1, "a ⚠️, once a day")
        self.assertIn("the two differ", warned[0])

    def test_the_bins_copy_goes_when_storage_has_the_same_file(self):
        f = self.pinned_in_the_bin()
        self.in_storage(f, "x")
        self.distribute_quietly()
        self.assertEqual(self.in_storage(f), "x")
        self.assertNotIn(f, self.binned())

    def test_a_bad_copy_in_the_bin_goes_when_storages_is_the_manifests(self):
        f = self.pinned_in_the_bin()
        self.in_storage(f, "x")
        with open(os.path.join(pk.BIN, f), "w", encoding="utf-8") as fh:
            fh.write("cut sh")
        self.distribute_quietly()
        self.assertEqual(self.in_storage(f), "x")
        self.assertNotIn(f, self.binned())

    def test_two_copies_are_both_kept_when_neither_is_the_manifests(self):
        f = self.pinned_in_the_bin()
        self.in_storage(f, "another")
        with open(os.path.join(pk.BIN, f), "w", encoding="utf-8") as fh:
            fh.write("cut sh")
        out = self.distribute_quietly()
        self.assertEqual(self.in_storage(f), "another")
        self.assertIn(f, self.binned())
        self.assertTrue(any("neither is its manifest's" in x for x in out), out)

    def test_a_bin_that_cant_be_listed_is_a_log_line(self):
        def refuse(*a, **k):
            raise OSError(5, "Input/output error")
        self.patch("in_bin", refuse)
        out = []
        pk.unbin_pins(self.tree, out.append)
        self.assertEqual(out, [f"lifecycle: no pinned image taken out of the recycle bin on {LOCAL}: OSError: "
                               "[Errno 5] Input/output error"])

    def test_the_runner_empties_the_bin_oldest_first_for_room(self):
        """Free space is read once and each deleted file's blocks added (ZFS frees them late): 1 MiB files, 5 GiB
        free, 1.5 MiB more needed: the two oldest go, the newest stays."""
        now = time.time()
        files = ["img-hello-1.0.0-1.qcow2", "img-hello-1.0.0-2.qcow2", "img-hello-1.0.0-3.qcow2"]
        for i, f in enumerate(files):
            with open(os.path.join(pk.BIN, f), "wb") as fh:
                fh.write(os.urandom(2**20))
            os.utime(os.path.join(pk.BIN, f), (now - (3 - i) * 86400,) * 2)
        reads, out = [], []
        with mock.patch.object(pk, "free_gib", lambda n: reads.append(n) or 5):
            freed = pk.make_room(LOCAL, 5 + 1.5 / 1024, out.append)
        self.assertEqual(self.binned(), files[2:], "the two oldest went, then there was room")
        self.assertEqual(reads, [LOCAL], "read once, never again after a delete")
        self.assertGreaterEqual(freed, 5 + 1.5 / 1024)
        self.assertEqual(len(out), 2, out)
        with mock.patch.object(pk, "free_gib", lambda n: self.fail("another node's bin isn't this one's")):
            self.assertEqual(pk.make_room("node3", 15, out.append), 0)

    def test_a_pinned_image_is_never_deleted_for_room(self):
        """A refresh or distribute may be about to take it out: a build makes room without the library lock."""
        files = ["img-hello-1.0.0-1.qcow2", "img-hello-1.0.0-2.qcow2"]
        for i, f in enumerate(files):
            with open(os.path.join(pk.BIN, f), "w", encoding="utf-8") as fh:
                fh.write("x")
            os.utime(os.path.join(pk.BIN, f), (time.time() - (2 - i) * 86400,) * 2)
        lt = next(n for n, d in self.tree["launch-templates"].items() if d["recipe"] == "hello")
        self.tree["launch-templates"][lt]["pin"] = files[0]
        with mock.patch.object(pk, "free_gib", lambda n: 1):
            pk.make_room(LOCAL, 15, [].append, pk.pins(self.tree))
            self.assertEqual(self.binned(), files[:1], "the older one stays")
            self.assertEqual(pk.make_room(LOCAL, 15, [].append, pk.pins(self.tree)), 0, "nothing else to delete")
        asked = []
        with mock.patch.object(pk, "make_room", lambda n, gib, log, pinned: asked.append(pinned) or 0):
            self.run_it()
        self.assertTrue(asked and all(p == {files[0]} for p in asked), asked)

    def test_an_image_in_the_bin_keeps_its_baseline_on_the_runner(self):
        bdir = os.path.join(pk.LIB, "baselines")
        os.makedirs(bdir)
        for f in ("img-hello-1.0.0-1.files.gz", "img-hello-1.0.0-2.files.gz"):
            with open(os.path.join(bdir, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        with open(os.path.join(pk.BIN, "img-hello-1.0.0-1.qcow2"), "w", encoding="utf-8") as fh:
            fh.write("x")
        manifests = {"hello": [{"image": f"img-hello-1.0.0-{b}", "file": f"img-hello-1.0.0-{b}.qcow2",
                                "baseline": {"file": f"img-hello-1.0.0-{b}.files.gz", "sha256": "x"}} for b in (1, 2)]}
        pk.sync_baselines(LOCAL, LOCAL, {}, print, set(), manifests)
        self.assertEqual(sorted(os.listdir(bdir)), ["img-hello-1.0.0-1.files.gz"])

    # ---- the archive (hooks.archive, hooks.restore)
    ARCHIVE = ("/x/archive", "--image={image}", "{path}", "{kind}", "{manifest}", "{baseline}")

    def old_hello_with_manifests(self):
        """old_hello_here's four images, on the runner and node3, each with a manifest (image bytes b"x") and a
        baseline on the runner (bytes b"baseline <n>"); their names."""
        files = self.old_hello_here()
        r = self.remote("node3")
        os.makedirs(r)
        mdir, bdir = os.path.join(pk.LIB, "images", "hello"), os.path.join(pk.LIB, "baselines")
        os.makedirs(mdir)
        os.makedirs(bdir)
        for b, f in enumerate(files, 1):
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
            with open(os.path.join(bdir, f"{f[:-6]}.files.gz"), "wb") as fh:
                fh.write(b"baseline %d" % b)
            with open(os.path.join(mdir, f"1.0.0-{b}.json"), "w", encoding="utf-8") as fh:
                json.dump({"image": f[:-6], "file": f, "recipe": "hello", "version": "1.0.0", "build": b,
                           "kind": "vm", "created": f"2026-10-0{b}T03:00", "sha512": hashlib.sha512(b"x").hexdigest(),
                           "size": 1, "baseline": {"file": f"{f[:-6]}.files.gz",
                                                   "sha256": hashlib.sha256(b"baseline %d" % b).hexdigest()}}, fh)
        self.node(nodes={LOCAL: "online", "node3": "online"})
        return files

    def archive_hook(self, calls, fails=(), code=None):
        """A node_run standing in for hooks.archive (other commands, the journal prune, exit 0): records (node,
        the hook's argv, whether the image was still on the runner and on node3, whether its baseline was on the
        runner, whether it was on node3), and exits 1 for an image in <fails> (or the code <code> gives), or raises
        it if it's an exception. The hook runs under coreutils' timeout, its own timeout 30 s past timeout's."""
        real = pk.node_run

        def run(node, argv, timeout):
            if argv[:3] != ["timeout", "-k", "15"] or argv[4] != self.ARCHIVE[0]:
                return real(node, argv, timeout)
            self.assertEqual(timeout, int(argv[3]) + 30)
            argv = argv[4:]
            f = argv[1].removeprefix("--image=")
            calls.append((node, argv, os.path.exists(os.path.join(pk.IMPORT_DIR, f)),
                          os.path.exists(os.path.join(self.remote("node3"), f)), os.path.exists(argv[-1]),
                          os.path.exists(os.path.join(self.d, "nodes", "node3", "lib", "baselines",
                                                      os.path.basename(argv[-1])))))
            if isinstance(fails, BaseException):
                raise fails
            return subprocess.CompletedProcess(argv, code if code is not None else 1 if f in fails else 0, "stored",
                                               "backend down")
        return run

    def test_with_hooks_archive_each_image_is_archived_once_before_any_delete(self):
        files = self.old_hello_with_manifests()
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            out = self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={f}" for f in files[:2]],
                         "once each, the oldest two only, oldest first")
        self.assertTrue(all(c[0] == LOCAL and c[2] and c[3] for c in calls), "on the runner, before any delete")
        self.assertEqual(calls[0][1][2:], [os.path.join(pk.IMPORT_DIR, files[0]), "vm",
                                           os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"),
                                           os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")])
        self.assertIn(f"lifecycle: {files[0]} archived from {LOCAL}: stored", out)
        self.assertEqual(self.binned(), files[:2], "then pruned as before")
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), files[2:])

    def test_a_failed_archive_keeps_the_image_everywhere_and_the_next_run_tries_again(self):
        files = self.old_hello_with_manifests()
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls, fails={files[0]})):
            out = self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={files[0]}"], "tried once in the run, not once per "
                         "node, and the newer one not before it")
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, files[0])), "kept on the runner")
        self.assertIn(files[0], os.listdir(self.remote("node3")), "and on node3")
        self.assertEqual(self.binned(), [], "nothing deleted")
        self.assertIn(files[1], os.listdir(self.remote("node3")))
        self.assertIn(f"lifecycle: {files[1]} kept on {LOCAL}: not archived ({files[0]}, which is older, has to be "
                      "archived first); the next run tries again", out)
        self.assertIn(f"lifecycle: {files[0]} kept on node3: not archived (hooks.archive on {LOCAL} exited 1: "
                      "backend down); the next run tries again", out)
        self.assertEqual([t for a, t in self.posts if a and "not archived" in t],
                         [f":warning: lifecycle: 2 image(s) not archived, so kept on every node, the next run trying "
                          f"again: {files[0]}: hooks.archive on {LOCAL} exited 1: backend down"])
        calls.clear()
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={f}" for f in files[:2]], "both, oldest first")
        self.assertTrue(all(c[4] for c in calls), "their baselines were kept on the runner for the retry")
        self.assertEqual(self.binned(), files[:2])
        self.assertNotIn(files[0], os.listdir(self.remote("node3")))

    def test_several_waiting_images_are_archived_oldest_first_and_no_time_left_keeps_the_newer_ones(self):
        files = self.old_hello_with_manifests()
        calls, real = [], time.monotonic
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "lifecycle_keep", lambda tree: 1), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            # The first archive uses up the distribute's time
            with mock.patch.object(time, "monotonic", lambda: real() + (10 ** 6 if calls else 0)):
                out = self.distribute_quietly()
            self.assertEqual([c[1][1] for c in calls], [f"--image={files[0]}"], "the oldest only")
            self.assertEqual(self.binned(), files[:1])
            self.assertEqual(sorted(os.listdir(self.remote("node3"))), files[1:])
            self.assertIn(f"lifecycle: {files[2]} kept on node3: not archived ({files[1]}, which is older, has to be "
                          "archived first); the next run tries again", out)
            calls.clear()
            self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={f}" for f in files[1:3]], "the rest, in order")
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), files[3:])

    def test_the_archive_order_holds_across_nodes(self):
        """The runner, pruned first, holds the second oldest image; only node3 holds the oldest: that one is archived
        first, from node3, and one the hook refuses there keeps the runner's newer one too."""
        files = self.old_hello_with_manifests()
        self.assertLess(LOCAL, "node3")
        os.remove(os.path.join(pk.IMPORT_DIR, files[0]))
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls, fails={files[0]})):
            self.distribute_quietly()
        self.assertEqual([(c[0], c[1][1]) for c in calls], [("node3", f"--image={files[0]}")])
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, files[1])), "the runner's newer one waits")
        calls.clear()
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            self.distribute_quietly()
        self.assertEqual([(c[0], c[1][1]) for c in calls],
                         [("node3", f"--image={files[0]}"), (LOCAL, f"--image={files[1]}")])
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), files[2:])

    def test_an_image_with_no_manifest_holds_no_newer_one_back_and_isnt_the_one_the_alert_names(self):
        files = self.old_hello_with_manifests()
        lost = "img-hello-0.9.0-1.qcow2"
        with open(os.path.join(self.remote("node3"), lost), "w", encoding="utf-8") as fh:
            fh.write("x")
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls, fails={files[1]})):
            self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={f}" for f in files[:2]], "both tried")
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), [lost, *files[1:]])
        self.assertEqual([t for a, t in self.posts if a and "not archived" in t],
                         [f":warning: lifecycle: 2 image(s) not archived, so kept on every node, the next run trying "
                          f"again: {files[1]}: hooks.archive on {LOCAL} exited 1: backend down"])

    def test_the_archive_runs_where_the_image_is(self):
        """The runner's recycle bin holds it: archived from there. The runner has no copy at all: from the node
        pruning it, with that node's path."""
        files = self.old_hello_with_manifests()
        os.replace(os.path.join(pk.IMPORT_DIR, files[0]), os.path.join(pk.BIN, files[0]))
        os.remove(os.path.join(pk.IMPORT_DIR, files[1]))
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            self.distribute_quietly()
        self.assertEqual(sorted((c[0], c[1][1], c[1][2]) for c in calls),
                         [(LOCAL, f"--image={files[0]}", os.path.join(pk.BIN, files[0])),
                          ("node3", f"--image={files[1]}", os.path.join(pk.IMPORT_DIR, files[1]))])
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), files[2:])
        self.assertTrue([c[5] for c in calls if c[0] == "node3"][0], "node3 had the runner's baseline before the hook")

    def test_an_archive_from_a_node_without_the_runners_baseline_isnt_run(self):
        """The runner has no copy of the image and has lost its baseline: not archived from the node either, whose
        own copy of the baseline may be gone (https://github.com/sethkor/pvebakery/issues/220)."""
        files = self.old_hello_with_manifests()
        os.remove(os.path.join(pk.IMPORT_DIR, files[0]))
        os.remove(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"))
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            out = self.distribute_quietly()
        self.assertNotIn(f"--image={files[0]}", [c[1][1] for c in calls])
        self.assertIn(files[0], os.listdir(self.remote("node3")), "kept on node3")
        self.assertTrue(any(f"{files[0]} kept on node3: not archived (its baseline isn't in" in x for x in out), out)

    def test_an_archive_whose_baseline_cant_be_copied_to_the_node_isnt_run(self):
        """Archived from node3 (the runner has no copy): a copy of the runner's baseline that fails (a broken
        transfer, a sha256 that doesn't check) refuses the archive before the hook runs, and the image is kept."""
        files = self.old_hello_with_manifests()
        os.remove(os.path.join(pk.IMPORT_DIR, files[0]))
        real, broke = pk.put_file, []

        def put_file(node, src, dst, *a, **kw):
            if dst.endswith("img-hello-1.0.0-1.files.gz") and not broke:
                broke.append(node)
                raise RuntimeError("img-hello-1.0.0-1.files.gz on node3: sha256 doesn't check")
            return real(node, src, dst, *a, **kw)
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)), \
                mock.patch.object(pk, "put_file", put_file):
            out = self.distribute_quietly()
        self.assertEqual(broke, ["node3"])
        self.assertNotIn(f"--image={files[0]}", [c[1][1] for c in calls], "the hook isn't run")
        self.assertIn(files[0], os.listdir(self.remote("node3")), "kept on node3")
        self.assertTrue(any(f"{files[0]} kept on node3: not archived (its baseline couldn't be copied to node3 "
                            "(RuntimeError)" in x for x in out), out)
        self.assertTrue(os.path.exists(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")),
                        "the runner keeps it for the next try")

    def assert_archived_from_node3_next_run(self, first_run):
        """<first_run> distributes without node3, the only node still holding the oldest image, offering it to the
        archive: its baseline stays on the runner, so the next run archives it from node3, then removes both."""
        files = self.old_hello_with_manifests()
        os.remove(os.path.join(pk.IMPORT_DIR, files[0]))
        baseline = os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            first_run()
            self.assertNotIn(f"--image={files[0]}", [c[1][1] for c in calls], "not offered yet")
            self.assertTrue(os.path.exists(baseline), "kept on the runner")
            self.node(nodes={LOCAL: "online", "node3": "online"})
            self.distribute_quietly()
        self.assertIn(("node3", f"--image={files[0]}"), [(c[0], c[1][1]) for c in calls], "archived from node3")
        self.assertNotIn(files[0], os.listdir(self.remote("node3")), "then deleted there")
        self.assertFalse(os.path.exists(baseline), "no node holds it: cleaned up")

    def test_an_offline_nodes_unarchived_image_keeps_its_baseline_on_the_runner(self):
        def offline():
            self.node(nodes={LOCAL: "online", "node3": "offline"})
            self.distribute_quietly()
        self.assert_archived_from_node3_next_run(offline)

    def test_an_image_on_a_node_whose_prune_failed_keeps_its_baseline_on_the_runner(self):
        real = pk.cached_files

        def cached_files(node, content):
            if node == "node3":
                raise RuntimeError("storage not answering")
            return real(node, content)

        def prune_fails():
            with mock.patch.object(pk, "cached_files", cached_files), \
                    mock.patch.object(pk, "running_images", lambda: set()):
                self.assertEqual(pk.distribute(self.tree, log=lambda x: None), 1)
        self.assert_archived_from_node3_next_run(prune_fails)

    def test_an_image_on_a_node_that_is_behind_and_whose_copy_fails_keeps_its_baseline(self):
        def copy_fails():   # node3 back with only the two oldest: both within its newest two, so none is offered
            for f in sorted(os.listdir(self.remote("node3")))[2:]:
                os.remove(os.path.join(self.remote("node3"), f))
            with mock.patch.object(pk, "copy_image", mock.Mock(side_effect=RuntimeError("no space"))), \
                    mock.patch.object(pk, "running_images", lambda: set()):
                self.assertEqual(pk.distribute(self.tree, log=lambda x: None), 1)
        self.assert_archived_from_node3_next_run(copy_fails)

    def test_an_image_within_another_nodes_keep_keeps_its_baseline_on_the_runner(self):
        def keep_raised():
            with mock.patch.object(pk, "lifecycle_keep", lambda tree: 4):
                self.distribute_quietly()
        self.assert_archived_from_node3_next_run(keep_raised)

    def test_an_offline_node_keeps_the_other_nodes_old_baselines_too(self):
        """Any of them may be the runner by the time it's back."""
        self.old_hello_with_manifests()
        bdir = os.path.join(self.d, "nodes", "node3", "lib", "baselines")
        os.makedirs(bdir)
        old = os.path.join(bdir, "img-hello-1.0.0-9.files.gz")
        with open(old, "w", encoding="utf-8") as f:
            f.write("x")
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook([])):
            self.node(nodes={LOCAL: "online", "node3": "online", "node4": "offline"})
            self.distribute_quietly()
            self.assertTrue(os.path.exists(old), "kept")
            self.node(nodes={LOCAL: "online", "node3": "online"})
            self.distribute_quietly()
        self.assertFalse(os.path.exists(old), "removed once every node is seen")

    def test_an_archive_that_times_out_is_not_archived(self):
        """timeout's 124 (TERM sent to the hook's process group), or its KILL after it (-9, 137 from a shell): kept,
        the log says so."""
        files = self.old_hello_with_manifests()
        for code in (124, 137, -9):
            calls = []
            with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                    mock.patch.object(pk, "node_run", self.archive_hook(calls, code=code)):
                out = self.distribute_quietly()
            self.assertTrue(calls, code)
            self.assertTrue(any(f"{files[0]} kept on node3: not archived (hooks.archive on {LOCAL}: timed out after "
                                in x and f"(or exited {code}): backend down); " in x for x in out), out)
            self.assertTrue(all(f in os.listdir(self.remote("node3")) for f in files), code)

    def test_an_archive_that_cant_run_or_has_no_time_left_keeps_the_image(self):
        files = self.old_hello_with_manifests()
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls, fails=OSError("no such file"))):
            out = self.distribute_quietly()
        self.assertIn(f"lifecycle: {files[0]} kept on node3: not archived (hooks.archive on {LOCAL}: OSError); the "
                      "next run tries again", out)
        calls.clear()
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)), \
                mock.patch.object(pk, "DISTRIBUTE_BUDGET", -1):
            out = self.distribute_quietly()
        self.assertEqual(calls, [], "no archive starts past the budget")
        self.assertIn(f"lifecycle: {files[0]} kept on node3: not archived (the step's -1 s are used up); the next run "
                      "tries again", out)
        self.assertTrue(all(f in os.listdir(self.remote("node3")) for f in files))

    def test_an_image_whose_baseline_the_runner_lost_isnt_archived(self):
        files = self.old_hello_with_manifests()
        os.remove(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"))
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            out = self.distribute_quietly()
        self.assertEqual([c[1][1] for c in calls], [f"--image={files[1]}"])
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, files[0])))
        self.assertTrue(any(f"{files[0]} kept on {LOCAL}: not archived (its baseline isn't in" in x for x in out), out)

    def test_an_image_with_no_manifest_isnt_archived_so_is_kept(self):
        r = self.node3_with_old_builds()   # no manifests; keep-two's keep: 2
        calls = []
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), \
                mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            out = self.distribute_quietly()
        self.assertEqual(calls, [], "the hook isn't run without a manifest")
        self.assertEqual(len([f for f in os.listdir(r) if f.startswith("img-hello-")]), 6, "none pruned")
        self.assertIn("lifecycle: img-hello-0.9.0-1.qcow2 kept on node3: not archived (no manifest on the runner "
                      "records it, so it can't be archived (or restored)); the next run tries again", out)

    def test_without_hooks_archive_the_lifecycle_runs_no_archive(self):
        files = self.old_hello_with_manifests()
        calls = []
        with mock.patch.object(pk, "node_run", self.archive_hook(calls)):
            out = self.distribute_quietly()
        self.assertEqual(calls, [])
        self.assertFalse([x for x in out if "archive" in x], out)
        self.assertEqual(self.binned(), files[:2], "pruned as before")

    RESTORE = ("/x/restore", "{image}", "--to={dest}", "{baseline}", "{kind}", "{manifest}")

    def restore_hook(self, image=b"x", baseline=b"baseline 1", code=0, seen=None):
        """A node_run standing in for hooks.restore: writes <image> and <baseline> (None: not written) where it's
        told, then exits <code>; each call's (node, argv) into <seen>."""
        def run(node, argv, timeout):
            self.assertEqual(argv[0], self.RESTORE[0])
            (seen if seen is not None else []).append((node, argv))
            for path, data in ((argv[2].removeprefix("--to="), image), (argv[3], baseline)):
                if data is not None:
                    with open(path, "wb") as fh:
                        fh.write(data)
            return subprocess.CompletedProcess(argv, code, "", "no such snapshot" if code else "")
        return run

    def archived_first_image(self):
        """old_hello_with_manifests, distributed (archived), and its first image's binned copy and baseline gone,
        as once the bin has expired it."""
        files = self.old_hello_with_manifests()
        with mock.patch.object(pk, "ARCHIVE_HOOK", self.ARCHIVE), mock.patch.object(pk, "node_run",
                                                                                    self.archive_hook([])):
            self.distribute_quietly()
        os.remove(os.path.join(pk.BIN, files[0]))
        os.remove(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"))
        return files[0]

    def restore(self, name, hook):
        err = io.StringIO()
        out = []
        with mock.patch.object(pk, "RESTORE_HOOK", self.RESTORE), mock.patch.object(pk, "node_run", hook), \
                mock.patch.object(pk, "free_gib", lambda n: 100), mock.patch.object(sys, "stderr", err):
            rc = pk.restore_image(name, log=out.append)
        return rc, err.getvalue(), out

    def leftovers(self):
        return [f for d in (pk.IMPORT_DIR, os.path.join(pk.LIB, "baselines")) for f in os.listdir(d)
                if f.endswith(".part")]

    def test_restore_image_puts_an_archived_image_and_its_baseline_back(self):
        f = self.archived_first_image()
        seen = []
        rc, err, out = self.restore(f, self.restore_hook(seen=seen))
        self.assertEqual(rc, 0, err)
        self.assertEqual(seen, [(LOCAL, [self.RESTORE[0], f, f"--to={os.path.join(pk.IMPORT_DIR, f)}.part",
                                         os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz.part"), "vm",
                                         os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")])])
        with open(os.path.join(pk.IMPORT_DIR, f), "rb") as fh:
            self.assertEqual(fh.read(), b"x")
        with open(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"), "rb") as fh:
            self.assertEqual(fh.read(), b"baseline 1")
        self.assertEqual(self.leftovers(), [])
        self.assertIn(f"pin: {f}", out[0])

    def test_restore_image_refuses_a_sha512_or_baseline_mismatch_and_a_failed_hook(self):
        f = self.archived_first_image()
        for hook, why in ((self.restore_hook(image=b"y"), "the image hooks.restore wrote has sha512"),
                          (self.restore_hook(baseline=b"other"), "the baseline hooks.restore wrote has sha256"),
                          (self.restore_hook(baseline=None), "wrote no baseline"),
                          (self.restore_hook(image=None), "wrote no"),
                          (self.restore_hook(code=1), "hooks.restore exited 1: no such snapshot")):
            rc, err, out = self.restore(f, hook)
            self.assertEqual(rc, 1, why)
            self.assertIn(why, err)
            self.assertIn(f"{f} not restored", err)
            self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, f)), why)
            self.assertFalse(os.path.exists(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")), why)
            self.assertEqual(self.leftovers(), [], why)

    def test_restore_image_with_its_baseline_already_there_or_none_recorded(self):
        f = self.archived_first_image()
        bl = os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz")
        with open(bl, "wb") as fh:
            fh.write(b"baseline 1")
        rc, err, _ = self.restore(f, self.restore_hook(baseline=None))
        self.assertEqual(rc, 0, err)
        os.remove(os.path.join(pk.IMPORT_DIR, f))
        os.remove(bl)
        mf = os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")
        with open(mf, encoding="utf-8") as fh:
            m = json.load(fh)
        del m["baseline"]
        with open(mf, "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        rc, err, _ = self.restore(f, self.restore_hook(baseline=None))
        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, f)))
        self.assertEqual(self.leftovers(), [])

    def test_restore_image_refuses_without_room(self):
        f = self.archived_first_image()
        err = io.StringIO()
        with mock.patch.object(pk, "RESTORE_HOOK", self.RESTORE), \
                mock.patch.object(pk, "node_run", lambda *a: self.fail("the hook isn't run")), \
                mock.patch.object(pk, "free_gib", lambda n: 1), mock.patch.object(sys, "stderr", err):
            self.assertEqual(pk.restore_image(f, log=[].append), 1)
        self.assertIn("only 1.0 GiB free", err.getvalue())

    def test_restore_image_needs_the_hook_a_manifest_and_an_image_name(self):
        f = self.archived_first_image()
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.assertEqual(pk.restore_image(f, log=[].append), 2)
        self.assertIn("hooks.restore isn't set", err.getvalue())
        for name, code, why in (("img-hello-9.9.9-1.qcow2", 1, "no manifest of a published image records"),
                                ("../etc/passwd", 2, "isn't an image's file name")):
            rc, err, _ = self.restore(name, lambda *a: self.fail("the hook isn't run"))
            self.assertEqual((rc, why in err), (code, True), err)
        rc, err, out = self.restore("img-hello-1.0.0-4.qcow2", lambda *a: self.fail("the hook isn't run"))
        self.assertEqual(rc, 0)
        self.assertIn("already; nothing restored", out[0])

    def test_restore_image_through_main_on_the_runner_under_the_run_lock(self):
        f = self.archived_first_image()
        with mock.patch.object(pk, "RESTORE_HOOK", self.RESTORE), \
                mock.patch.object(pk, "node_run", self.restore_hook()), \
                mock.patch.object(pk, "free_gib", lambda n: 100), \
                mock.patch.object(pk, "check_all", lambda root: self.tree), \
                redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with open(os.path.join(pk.LIB, "run.lock"), "w", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(pk.main(["restore-image", f]), 1, "a job holds the lock")
            self.assertIn("a build, refresh or distribute is running", err.getvalue())
            self.assertFalse(os.path.exists(os.path.join(pk.IMPORT_DIR, f)))
            self.assertEqual(pk.main(["restore-image", f]), 0, err.getvalue())
        self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, f)))

    def test_a_reverted_version_bump_keeps_the_new_lower_version_image(self):
        # hello 1.1.0 was built three times, then reverted: the recipe is 1.0.0 again
        del self.tree["distribution"]["keep-two"]   # every-node's keep: 3 (keep-two would make it 2)
        imp, mdir = os.path.join(self.d, "import_dir"), os.path.join(self.d, "lib", "images", "hello")
        os.makedirs(mdir)
        for n in (1, 2, 3):
            f = f"img-hello-1.1.0-{n}.qcow2"
            with open(os.path.join(imp, f), "w", encoding="utf-8") as fh:
                fh.write(f"old {n}")
            with open(os.path.join(mdir, f"1.1.0-{n}.json"), "w", encoding="utf-8") as fh:
                json.dump({"image": f[:-6], "file": f, "created": f"2026-10-1{n}T03:00", "sha512": "x", "size": 5}, fh)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        left = sorted(os.listdir(imp))
        self.assertIn("img-hello-1.0.0-4.qcow2", left, "a new number, not a second 1.0.0-1; and kept")
        self.assertNotIn("img-hello-1.1.0-1.qcow2", left, "the oldest built goes, not the lowest version")
        self.assertEqual(len([f for f in left if f.startswith("img-hello-")]), 3)

    def test_build_numbers_never_reuse_one_on_disk(self):
        imp = os.path.join(self.d, "import_dir")
        with open(os.path.join(imp, "img-hello-1.0.0-5.qcow2"), "w", encoding="utf-8") as f:
            f.write("an image whose state record was lost")
        rc, _ = self.run_it()
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(imp, "img-hello-1.0.0-6.qcow2")))
        with open(os.path.join(imp, "img-hello-1.0.0-5.qcow2"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "an image whose state record was lost", "never overwritten")

    def test_remove_refuses_files_that_arent_ours(self):
        with self.assertRaises(RuntimeError):
            pk.remove_file("node3", LOCAL, "vm-777-disk-0.qcow2", print)

    def test_a_node_failing_doesnt_stop_the_others(self):
        self.node(nodes={LOCAL: "online", "node3": "online", "gone": "online"}, unreachable=["gone"])
        self.run_it()
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 1)
        self.assertTrue(any("gone: FAILED" in x for x in out), out)
        self.assertTrue(os.listdir(self.remote("node3")))

    def test_distribute_waits_for_a_running_build_or_refresh(self):
        os.makedirs(pk.LIB, exist_ok=True)
        with open(os.path.join(pk.LIB, "run.lock"), "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = pk.main(["distribute"])
        self.assertEqual(rc, 0)
        self.assertIn("a build or refresh is running; it distributes when done", out.getvalue())

    # ---- the CVE scan: the parent's own scanner; unknown, never zero, when it can't tell
    def cves(self):
        with open(os.path.join(self.d, "lib", "images", "hello", "1.0.0-1.json"), encoding="utf-8") as f:
            return json.load(f)["cves"]

    def test_cve_scan_debsecan_is_unchanged(self):
        """Both Debian parents name debsecan; its counts, its manifest record and its message are as before."""
        self.assertEqual({p.scanner for p in pk.BUILTIN.values() if p.distro == "debian"}, {"debsecan"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cves(), {"fixable": 2, "high": 1, "remote": 1, "scanner": "debsecan --only-fixed"})
        self.assertIn("2 CVEs with a fix (1 high)", self.posts[-1][1])
        self.assertEqual(sum("debsecan" in sc for sc in self.scripts("test")), 1)

    def test_cve_scan_finding_nothing_is_zero(self):
        self.node(cve_out="")
        self.run_it()
        self.assertEqual(self.cves(), {"fixable": 0, "high": 0, "remote": 0, "scanner": "debsecan --only-fixed"})
        self.assertIn("0 CVEs with a fix (0 high)", self.posts[-1][1])

    def test_cve_scan_failing_is_recorded_as_unknown_not_fatal(self):
        self.node(fail=["test|debsecan"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        cves = self.cves()
        self.assertEqual((cves["unknown"], cves["scanner"]), ("failed", "debsecan --only-fixed"))
        self.assertIn("error", cves)
        self.assertNotIn("fixable", cves, "never zero")
        self.assertIn("CVEs unknown (scan didn't run)", self.posts[-1][1])
        self.assertIn("CVEs unknown (scan didn't run)", pk.summary(self.tree, NOW))

    def test_cve_scan_output_that_doesnt_parse_is_unknown(self):
        self.node(cve_out="CVE-2026-0001 libfoo (fixed)\nWarning: the tracker's format changed\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        cves = self.cves()
        self.assertEqual((cves["unknown"], cves["scanner"]), ("unparsed", "debsecan --only-fixed"))
        self.assertIn("the tracker's format changed", cves["error"])
        self.assertNotIn("fixable", cves, "one line counted, the rest unread: neither 1 nor 0")
        self.assertIn("CVEs unknown (scanner output not understood)", self.posts[-1][1])

    def no_scanner(self, **kw):
        """hello's parent (the VM one) with no CVE scanner, or with <kw> changed."""
        vm = pk.BUILTIN["debian-13-genericcloud"]
        p = mock.patch.dict(pk.BUILTIN, {vm.name: dataclasses.replace(vm, **(kw or {"scanner": ""}))})
        p.start()
        self.addCleanup(p.stop)

    def test_a_parent_with_no_scanner_records_unknown(self):
        self.no_scanner()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cves(), {"error": "no CVE scanner for parent debian-13-genericcloud",
                                       "unknown": "no-scanner"})
        self.assertFalse(any("debsecan" in sc for sc in self.scripts("test")), "nothing scanned")
        self.assertIn("CVEs unknown (no scanner for its parent)", self.posts[-1][1])
        self.assertIn("hello: img-hello-1.0.0-1, 0 d old, CVEs unknown (no scanner for its parent)",
                      pk.summary(self.tree, NOW))

    def test_a_scanner_with_no_implementation_records_unknown(self):
        other = pk.CveScanner(name="other-scanner", family="deb", title="Another scanner")
        p = mock.patch.dict(pk.SCANNERS, {other.name: other})
        p.start()
        self.addCleanup(p.stop)
        self.no_scanner(scanner=other.name)
        self.run_it()
        self.assertEqual(self.cves(), {"error": "CVE scanner other-scanner has no implementation",
                                       "unknown": "no-scanner"})
        self.assertFalse(any("debsecan" in sc for sc in self.scripts("test")))

    def test_export_reads_the_zvol_as_raw(self):
        self.run_it()
        self.assertIn("qemu-img convert -f raw -O qcow2", self.calls())
