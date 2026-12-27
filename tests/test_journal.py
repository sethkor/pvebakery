"""The journal has every notification, once, whatever notify.backend is (common.slack, common.journal): with the
default, none, it's the only place a failure's reason goes. On a stub node, with the real common.slack."""
import io
import os
import shutil
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, pk

SLACK = pk.slack   # BuildBase puts a stand-in there
PAGE = "/var/www/hello/index.html"   # what hello's build phase writes (step Page)


class Broken(io.StringIO):
    """A stderr whose reader has gone."""

    def write(self, text):
        raise BrokenPipeError(32, "Broken pipe")


class Notify(unittest.TestCase):
    def post(self, text, err, backend="none", command=()):
        with mock.patch.object(pk, "NOTIFY", backend), mock.patch.object(pk, "NOTIFY_COMMAND", command), \
                mock.patch.object(sys, "stderr", err):
            return SLACK(text, alert=True)

    def test_every_backend_prints_the_text_as_given(self):
        for backend, command, went in (("none", (), False), ("command", ("/bin/sh", "-c", "exit 0"), True),
                                       ("command", ("/bin/sh", "-c", "exit 3"), False)):
            err = io.StringIO()
            self.assertEqual(self.post(":x: a <b> @c", err, backend, command), went)
            self.assertEqual(err.getvalue().splitlines()[0], "pvebakery: :x: a <b> @c")
            self.assertEqual(err.getvalue().count(":x: a <b> @c"), 1)
        with mock.patch.object(pk, "WEBHOOKS", "/nonexistent"):
            err = io.StringIO()
            self.assertFalse(self.post("no webhook", err, "slack"))
        self.assertIn("pvebakery: no webhook\n", err.getvalue())

    def test_a_closed_or_broken_stderr_never_raises_and_still_posts(self):
        closed = io.StringIO()
        closed.close()
        for err in (closed, Broken()):
            self.assertFalse(self.post("x", err))
            self.assertTrue(self.post("x", err, "command", ("/bin/sh", "-c", "exit 0")))
            self.assertFalse(self.post("x", err, "command", ("/bin/sh", "-c", "exit 3")))
            self.assertFalse(self.post("x", err, "command", ("/nonexistent",)))


class Real(bakery.BuildBase):
    """The stub node with the real common.slack and notify.backend none."""

    def setUp(self):
        super().setUp()
        self.patch("slack", SLACK)
        self.patch("NOTIFY", "none")

    def once(self, text, out):
        self.assertEqual(out.count(text), 1, f"{text!r} in: {out}")

    def captured(self, fn, *a, **kw):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = fn(*a, **kw)
        return rc, out.getvalue()


class Builds(Real):
    def run_log(self):
        logs = [os.path.join(d, f) for d, _, fs in os.walk(pk.LOGS) for f in fs if f == "run.log"]
        self.assertEqual(len(logs), 1, logs)
        with open(logs[0], encoding="utf-8") as f:
            return f.read()

    def test_a_build_refused_for_space_says_why_with_the_numbers(self):
        self.node(avail=5 * 2**30)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("image pipeline hello failed at setup (free space)", out)
        self.assertRegex(out, r"only 5\.0 GiB free in pvebakery on \S+; needs \d+ for this build")
        self.once("GiB free in", out)

    def test_a_failed_step_is_said_once_and_kept_in_the_run_log(self):
        self.node(fail=[f"build|> '{PAGE}'"])
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.once("image pipeline hello failed at build", out)
        self.assertNotIn("FAILED at", out)
        self.assertIn("pipeline hello: FAILED at build", self.run_log())

    def test_a_node_the_image_isnt_copied_to_is_said_once(self):
        self.node(nodes={LOCAL: "online", "bad": "online"}, corrupt=["bad"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.once("distribute: bad: FAILED", out)
        self.assertIn("not copied to every node", out)
        self.assertIn("distribute: bad: FAILED", self.run_log())

    def test_an_unreadable_state_and_a_stop_are_said_once(self):
        os.makedirs(os.path.dirname(pk.STATE), exist_ok=True)
        with open(pk.STATE, "w", encoding="utf-8") as f:
            f.write("{trunc")
        out = self.run_it()[1]
        self.once("JSONDecodeError", out)
        self.patch("run_pipeline_locked", mock.Mock(side_effect=pk.BuildFailed("stopped", "signal 15", "stop")))
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.once("systemd stopped the run", out)

    def test_a_job_that_gives_up_on_the_lock_says_so_once(self):
        self.patch("is_runner", lambda: None)
        self.patch("mark_job", lambda *a: "node9")
        self.once("not started", self.run_it()[1])


class Commands(Real):
    def main(self, *argv):
        return self.captured(pk.main, list(argv))

    def ready(self):
        self.patch("check_all", lambda root: self.tree)
        self.patch("not_runner", lambda cmd: False)
        self.patch("storage_ready", lambda: None)

    def test_a_tree_that_fails_its_checks_names_each_problem_once(self):
        bad = os.path.join(self.d, "bad-tree")
        for d in bakery.TREE_DIRS:
            shutil.copytree(os.path.join(bakery.TREE, d), os.path.join(bad, d))
        for p in ("hello.yml", "hello-ct.yml"):
            with open(os.path.join(bad, "pipelines", p), "a", encoding="utf-8") as f:
                f.write("nonsense: 1\n")
        for argv in (["run", "hello"], ["refresh"], ["daily"], ["check"]):
            rc, out = self.main("--root", bad, *argv)
            self.assertEqual(rc, 1, argv)
            self.once("pipelines/hello.yml", out)
            self.once("pipelines/hello-ct.yml", out)

    def test_a_timers_failures_are_said_once(self):
        def broken(*a):
            raise KeyError("created")
        self.ready()
        self.patch("daily", broken)
        self.patch("summary", broken)
        for cmd in ("daily", "summary"):
            rc, out = self.main(cmd)
            self.assertEqual(rc, 1)
            self.once("KeyError", out)
        self.patch("storage_ready", lambda: "storage not mounted")
        self.once("storage not mounted", self.main("summary")[1])

    def test_a_check_that_cant_tell_is_said_once(self):
        self.patch("is_runner", lambda: "can't tell if this node is the runner (x)")
        for cmd in ("daily", "distribute"):
            self.once("can't tell", self.captured(pk.not_runner, cmd)[1])

    def test_the_weekly_summary_is_printed_once(self):
        self.ready()
        rc, out = self.main("summary")
        self.assertEqual(rc, 0, out)
        self.once("image pipeline, weekly", out)

    def test_a_corrupt_cache_record_is_said_once(self):
        path = os.path.join(self.d, "parents.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{trunc")
        self.once("unreadable", self.captured(pk.read_record, path)[1])


class Refreshes(Real, bakery.RefreshBase):
    def refresh(self):
        return self.captured(pk.refresh_all, self.tree, NOW)

    def test_a_refresh_is_said_once_and_so_is_its_failure(self):
        self.enable("hello")
        self.node(import_fail_create=True)
        out = self.run_it()[1]
        self.once("guest hello not refreshed", out)
        self.assertNotIn("refresh hello: FAILED", out)
        self.node(import_fail_create=False)
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.once("VM 9001 runs img-hello-1.0.0-1.qcow2", out)
        self.assertRegex(out, r"hello: refresh took \d+ s")

    def test_a_long_errors_lines_are_each_said_once(self):
        def broken(*a, **kw):
            raise subprocess.CalledProcessError(1, "qm", stderr="".join(f"line-{i}\n" for i in range(5)))
        self.enable("hello")
        self.patch("refresh", broken)
        out = self.refresh()[1]
        for i in range(5):
            self.once(f"line-{i}", out)

    def test_a_journal_not_exported_and_a_re_apply_not_started_are_said_once(self):
        log = types.SimpleNamespace(line=print, read_back=["web"])
        g = types.SimpleNamespace(node=LOCAL, lt={"name": "web"}, name="web", word="VM", vmid=9001)
        self.patch("node_run", lambda *a: subprocess.CompletedProcess([], 1, "", "no such disk"))
        out = self.captured(pk.export_journal, g, "z:vm-1-disk-0", None, "its destroy", log)[1]
        self.once("no such disk", out)
        self.patch("AFTER_READBACK", ("/x/apply",))
        self.patch("run", mock.Mock(side_effect=OSError("no systemd-run")))
        started, out = self.captured(pk.reapply, log)
        self.assertFalse(started)
        self.once("re-apply", out)


if __name__ == "__main__":
    unittest.main()
