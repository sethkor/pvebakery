"""What goes wrong beside a build or the daily run, not in what's built: a clean-up or log command that fails after the
image is tested, a systemd stop while the image is published or the sources are read, a directory that can't be read
before the build starts, a daily.json that doesn't parse and a unit that doesn't start. Each on a stub node: the build
or the rest of the run goes on where it can, and what's reported is what happened."""
import datetime
import os
import signal
import subprocess
import unittest
from unittest import mock

import bakery
from _build import Helpers
from bakery import NOW, OTHER, pk


class Interruptions(Helpers, bakery.BuildBase):
    def failing(self, match):
        """pve.run_on, but for a command whose words <match> takes, which fails as over a dropped connection."""
        real, hit = pk.run_on, []

        def run_on(node, argv, *a, **kw):
            if match(argv):
                hit.append(argv)
                raise subprocess.CalledProcessError(255, argv, "", "Connection closed")
            return real(node, argv, *a, **kw)
        self.patch("run_on", run_on)
        return hit

    def assert_built(self, rc, out):
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello"].get("image"), "img-hello-1.0.0-1", out)
        self.assertNotIn("failed", self.state()["hello"])
        self.assertTrue(os.path.isfile(os.path.join(pk.IMPORT_DIR, "img-hello-1.0.0-1.qcow2")))

    # ---- housekeeping

    def test_an_image_whose_size_cant_be_logged_is_still_built(self):
        hit = self.failing(lambda argv: argv[:3] == ["stat", "-c", "%s"])
        rc, out = self.run_it()
        self.assertTrue(hit, "the size was asked for")
        self.assert_built(rc, out)

    def test_a_copy_not_removed_from_the_build_node_is_still_published(self):
        """The image is here, its sha512 checked; the staging on the build node goes with the build's clean-up."""
        self.on_other()
        hit = self.failing(lambda argv: argv[:2] == ["rm", "-f"] and argv[-1].endswith(".qcow2"))
        rc, out = self.run_it()
        self.assertTrue(hit, "the removal was tried")
        self.assert_built(rc, out)
        self.assertIn(f"root@{OTHER} rm -rf {os.path.join(self.d, 'staging')}", self.calls(), "the clean-up's")

    # ---- a stop

    def test_a_stop_while_publishing_waits_until_the_image_is_recorded(self):
        real, sent = pk.shutil.move, []

        def move(*a, **kw):
            got = real(*a, **kw)
            if not sent:
                sent.append(1)
                signal.raise_signal(signal.SIGTERM)   # the image is in the library, its manifest isn't written yet
            return got
        with mock.patch.object(pk.shutil, "move", move):
            rc, out = self.run_it()
        self.assertTrue(sent)
        self.assert_built(rc, out)
        self.assertTrue(os.path.isfile(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")), "its manifest")
        self.assertIn("img-hello-1.0.0-1 built and tested", self.posts[-2][1])
        self.assertIn("distribute: stopped", self.posts[-1][1], "the stop still ended the run")

    def test_a_stop_while_a_source_is_read_is_a_stop(self):
        for what in ("resolve", "security_index"):
            with self.subTest(what), mock.patch.object(self, "posts", []):
                self.patch(what, lambda name: signal.raise_signal(signal.SIGTERM))
                rc, _ = self.run_it()
                self.assertEqual(rc, 1)
                self.assertIn("image pipeline hello failed at stopped (signal 15)", self.posts[-1][1])
                self.assertNotIn("unreachable", self.posts[-1][1])
                self.assertNotIn("qm create", self.calls())
                self.patch(what, {"resolve": lambda s: self.parent, "security_index": lambda name: {}}[what])

    # ---- before the build

    def test_a_staging_that_cant_be_read_here_backs_off_as_on_the_build_node(self):
        def unreadable(*a):
            raise OSError(5, "Input/output error")
        self.patch("sweep_staging", unreadable)
        try:
            rc, _ = self.run_it()
        except OSError as e:
            self.fail(f"the run ended with a traceback ({e})")
        self.assertEqual(rc, 1)
        self.assertIn("image pipeline hello failed at setup (staging)", self.posts[-1][1])
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup staging")
        self.assertNotIn("failed", self.state().get("hello", {}))

    def test_logs_that_cant_be_pruned_never_stop_a_build(self):
        old, real = os.path.join(pk.LOGS, "hello", "old"), os.path.getmtime
        os.makedirs(old)

        def getmtime(path):
            if path == old:
                raise PermissionError(13, "Permission denied", path)
            return real(path)
        with mock.patch.object(pk.os.path, "getmtime", getmtime):
            try:
                rc, out = self.run_it()
            except OSError as e:
                self.fail(f"the run ended with a traceback and no notification ({e}; {self.posts})")
        self.assert_built(rc, out)

    # ---- the daily run

    def test_a_bad_daily_json_is_read_as_empty_and_written_afresh(self):
        for text in ("{trunc", "\xff", "[]"):   # the last is JSON, but not an object
            with self.subTest(text):
                os.makedirs(pk.CLUSTER_LIB, exist_ok=True)
                with open(pk.daily_path(), "w", encoding="latin-1") as f:
                    f.write(text)
                try:
                    started, _ = self.daily()
                except ValueError as e:
                    self.fail(f"no build started: {type(e).__name__}: {e}")
                self.assertEqual(started, ["hello"])
                self.assertIn("daily.json", self.err.getvalue(), "said")
                self.assertIn("debian-13-genericcloud", pk.load_json(pk.daily_path())["sources"])

    def test_a_warning_over_a_bad_daily_json_still_posts_once_a_day(self):
        """A refresh's warnings (drift, a small root disk) go through daily.json too, with no daily run to mend it."""
        for text in ("{trunc", "[]"):
            with self.subTest(text), mock.patch.object(self, "posts", []):
                os.makedirs(pk.CLUSTER_LIB, exist_ok=True)
                with open(pk.daily_path(), "w", encoding="utf-8") as f:
                    f.write(text)
                log = mock.Mock()
                for _ in range(2):
                    pk.daily_warn("hello", "drift:hello", NOW, ":warning: guest hello: drift", log)
                self.assertEqual(self.posts, [(True, ":warning: guest hello: drift")])
                log.line.assert_called_once()
                self.assertIn("daily.json unreadable", log.line.call_args.args[0])
                self.assertEqual(list(pk.load_json(pk.daily_path())["alerted"]), ["drift:hello"], "written afresh")

    def test_a_unit_that_doesnt_start_doesnt_hold_up_the_others(self):
        self.tree["pipelines"]["hello-ct"] = {**bakery.tree()["pipelines"]["hello-ct"], "enabled": True}
        unit, real = f"{pk.UNIT_PREFIX}@hello.service", pk.subprocess.run

        def run(argv, *a, **kw):
            if unit in argv:
                raise subprocess.CalledProcessError(1, argv, "", "Failed to start: Transaction is destructive")
            return real(argv, *a, **kw)
        failed = None
        with mock.patch.object(pk.subprocess, "run", run):
            try:
                self.daily(NOW + datetime.timedelta(hours=1))
            except (subprocess.CalledProcessError, RuntimeError) as e:
                failed = str(e)
        self.assertEqual(self.node().get("started"),
                         [f"{pk.UNIT_PREFIX}@hello-ct.service", f"{pk.UNIT_PREFIX}-refresh.service"])
        self.assertIn(unit, failed or "", "the run still fails, so its alert names the unit")
        self.assertIn("Transaction is destructive", failed)


if __name__ == "__main__":
    unittest.main()
