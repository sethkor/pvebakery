"""Any node can be the runner: the library's state is the cluster's (cluster_state, storage_ready), only the runner
writes (runner.node or runner.check: jobs.is_runner, not_runner), a job anywhere in the cluster holds the lock
(run.json: other_job, mark_job, clear_job), and manifests reach every node (sync_manifests). On a stub node
(bakery.BuildBase) with the cluster's copy apart from this node's lib."""
import datetime
import io
import json
import os
import re
import shlex
import signal
import sys
import time
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, OTHER, pk

ELSEWHERE = "node3"   # another node of the cluster, neither this one nor the runner


class AnyNode(bakery.BuildBase):
    def setUp(self):
        super().setUp()
        self.patch("TREE", pk.TREE)   # main() sets it from --root

    def runner(self, rc, text=f"check: {LOCAL} isn't the runner ({OTHER} is)"):
        """runner.check: a script here that says <text> on stderr and exits <rc> (0 this node, 1 not, else can't
        tell); runner.node unset (never both)."""
        path = os.path.join(self.d, "runner")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(text)} >&2\nexit {rc}\n")
        os.chmod(path, 0o755)
        self.patch("RUNNER_NODE", None)
        self.patch("RUNNER_CHECK", (path, "check"))

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", err):
            rc = pk.main(["--root", bakery.TREE, *argv])
        return rc, out.getvalue() + err.getvalue()

    def local_lib(self, **files):
        for f, v in files.items():
            with open(os.path.join(pk.LIB, f), "w", encoding="utf-8") as fh:
                json.dump(v, fh)

    # --- the library state is the cluster's

    def test_the_clusters_state_is_used_as_it_is(self):
        os.makedirs(self.clib, exist_ok=True)
        with open(os.path.join(self.clib, "state.json"), "w", encoding="utf-8") as fh:
            json.dump({"hello": {"build": 3}}, fh)
        self.local_lib(**{"state.json": {"stale": {}}})   # a stale local copy: never read, never copied over it
        self.assertTrue(pk.cluster_state(lambda x: None))
        with open(os.path.join(self.clib, "state.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"hello": {"build": 3}})

    def test_no_state_anywhere_starts_empty_but_local_state_or_manifests_are_refused(self):
        self.assertTrue(pk.cluster_state(lambda x: None))
        with open(os.path.join(self.clib, "state.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {})
        os.remove(os.path.join(self.clib, "state.json"))
        self.local_lib(**{"guests.json": {"hello-pool": {"active": 9101}}})
        lines = []
        self.assertFalse(pk.cluster_state(lines.append))
        self.assertIn("guests.json", lines[-1])
        os.remove(os.path.join(pk.LIB, "guests.json"))
        os.makedirs(os.path.join(pk.LIB, "images", "hello"))
        with open(os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json"), "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        self.assertFalse(pk.cluster_state(lambda x: None))
        self.assertFalse(os.path.exists(os.path.join(self.clib, "state.json")))

    def test_root_commands_refuse_until_the_cluster_has_the_state(self):
        with open(os.path.join(pk.LIB, pk.READY), "w"):
            pass
        with mock.patch.object(pk, "MOUNTS", ("/",)):
            self.assertIn("state.json missing", pk.storage_ready())
            os.makedirs(self.clib, exist_ok=True)
            with open(os.path.join(self.clib, "state.json"), "w", encoding="utf-8") as fh:
                fh.write("{}\n")
            self.assertIsNone(pk.storage_ready())

    # --- only the runner writes

    def test_not_the_runner_timers_quiet_others_refused(self):
        self.runner(1)
        for argv, want in ((["daily"], 0), (["summary"], 0), (["distribute"], 1), (["refresh"], 1), (["cache"], 1),
                           (["storage"], 1), (["run", "hello"], 1)):
            rc, out = self.main(*argv)
            self.assertEqual(rc, want, argv)
            self.assertIn(f"{LOCAL} isn't the runner ({OTHER} is); not running", out, argv)
        self.assertEqual(self.posts, [])
        self.assertNotIn("qm", self.calls())

    def test_no_site_config_timers_quiet(self):
        """install.sh enables the timers before the site config is written: until then they exit 0, read no tree and
        post nothing, even with no runner configured (which alerts once there is a config)."""
        self.patch("CONFIG_FILE", None)
        self.patch("RUNNER_NODE", None)
        self.patch("RUNNER_CHECK", ())
        for cmd in ("daily", "summary"):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), mock.patch("sys.stderr", err):
                rc = pk.main(["--root", os.path.join(self.d, "no-tree"), cmd])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn(f"no site config ({pk.CONFIG_DEFAULT}, {pk.CONFIG_OLD} or $PVEBAKERY_CONFIG): "
                          f"not running {cmd}",
                          err.getvalue())
        self.assertEqual(self.posts, [])
        self.assertNotIn("qm", self.calls())

    def test_runner_node_names_the_runner(self):
        """runner.node: this node's name is the runner's, or it's a plain no (quiet from the timers)."""
        self.patch("RUNNER_CHECK", ())
        self.patch("RUNNER_NODE", OTHER)
        self.assertEqual(pk.is_runner(), f"{OTHER} is the runner (runner.node)")
        for argv, want in ((["daily"], 0), (["distribute"], 1), (["storage"], 1)):
            rc, out = self.main(*argv)
            self.assertEqual(rc, want, argv)
            self.assertIn(f"{OTHER} is the runner (runner.node); not running {argv[0]} here", out, argv)
        self.assertEqual(self.posts, [])
        self.patch("RUNNER_NODE", LOCAL)
        self.assertIsNone(pk.is_runner())

    def test_no_runner_configured_is_never_the_runner_and_alerts(self):
        self.patch("RUNNER_NODE", None)
        self.patch("RUNNER_CHECK", ())
        self.assertEqual(pk.is_runner(), pk.NO_RUNNER)
        self.assertEqual(self.main("distribute")[0], 1)
        self.assertEqual(self.posts, [])
        rc, _ = self.main("daily")
        self.assertEqual(rc, 0)
        self.assertTrue(any(alert and "daily run" in text and "no runner configured" in text
                            for alert, text in self.posts), self.posts)

    def test_a_broken_check_alerts_from_the_daily_run(self):
        self.runner(2)   # the check itself failed (not "no"): could be the runner, so never silent
        self.assertEqual(pk.is_runner(), "can't tell if this node is the runner (check exit 2)")
        rc, out = self.main("daily")
        self.assertEqual(rc, 0)
        self.assertTrue(any(alert and "daily run" in text and "didn't run" in text for alert, text in self.posts))
        self.posts.clear()
        self.runner(1)   # a plain "not the runner": quiet
        self.main("daily")
        self.assertEqual(self.posts, [])

    def test_a_crashed_or_unknown_check_is_cant_tell(self):
        """With runner.no_line, only that one line naming another node is a plain no; anything else from exit 1
        (a traceback, nothing, other text, or a line naming this node as the runner) is "can't tell"."""
        self.patch("NOT_RUNNER", re.compile(r"check: (\S+) isn't the runner \((\S+) is\)"))
        for text in ("Traceback (most recent call last):\n  File x\nKeyError: 'lease'", "", "something else",
                     f"check: {LOCAL} isn't the runner ({LOCAL} is)"):
            self.runner(1, text)
            self.assertTrue(pk.is_runner().startswith("can't tell"), text)
        self.runner(1)
        self.assertEqual(pk.is_runner(), f"check: {LOCAL} isn't the runner ({OTHER} is)", "the no line: a plain no")

    def test_no_quorum_for_the_job_mark_refuses_cleanly(self):
        self.patch("mark_job", mock.Mock(side_effect=OSError("Read-only file system")))
        rc, out = self.main("refresh")
        self.assertEqual(rc, 1)
        self.assertIn("run.json not written", out)
        rc, out = self.main("distribute")
        self.assertEqual(rc, 0)
        self.assertIn("run.json not written", out)

    def test_no_runner_script_is_never_the_runner(self):
        self.patch("RUNNER_NODE", None)
        self.patch("RUNNER_CHECK", (os.path.join(self.d, "missing"), "check"))
        for node in (ELSEWHERE, LOCAL):   # this node too: no fallback to any other rule
            with mock.patch.dict(os.environ, {"PVEBAKERY_NODE": node}):
                self.assertEqual(f"can't tell if this node is the runner (no {pk.RUNNER_CHECK[0]} here)", pk.is_runner())
                rc, _ = self.main("distribute")
                self.assertEqual(rc, 1)

    def test_daily_alerts_when_the_runner_cant_run_it(self):
        with open(os.path.join(pk.LIB, pk.READY), "w"):
            pass
        self.runner(0)
        with mock.patch.object(pk, "MOUNTS", ("/",)):   # the cluster has no state.json: storage_ready says why
            rc, _ = self.main("daily")
        self.assertEqual(rc, 1)
        self.assertTrue(any(alert and "didn't run" in text for alert, text in self.posts))

    def test_a_daily_run_stopped_by_systemd_alerts(self):
        """Its unit's TimeoutStartSec or a shutdown: SIGTERM mid-run posts the ❌ and exits 1, not silently."""
        with open(os.path.join(pk.LIB, pk.READY), "w"):
            pass
        self.runner(0)
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        err = io.StringIO()
        with mock.patch.object(pk, "daily", lambda *a, **kw: os.kill(os.getpid(), signal.SIGTERM)), \
                redirect_stdout(io.StringIO()), mock.patch("sys.stderr", err), self.assertRaises(SystemExit) as cm:
            pk.main(["--root", bakery.TREE, "daily"])
        self.assertIn("daily run on", err.getvalue(), "the journal has it too")
        self.assertEqual(cm.exception.code, 1)
        self.assertTrue(any(alert and "daily run" in text and "was stopped (signal 15)" in text
                            for alert, text in self.posts), self.posts)

    def test_the_runner_runs(self):
        self.runner(0)
        self.assertIsNone(pk.is_runner())
        rc, out = self.main("run", "--dry-run", "--state", os.path.join(self.d, "other.json"))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("isn't the runner", out)

    # --- a job anywhere holds the lock

    def job(self, node, age=60):
        os.makedirs(self.clib, exist_ok=True)
        with open(os.path.join(self.clib, "run.json"), "w", encoding="utf-8") as fh:
            json.dump({"node": node, "pid": 1, "what": "build hello-files", "started": time.time() - age}, fh)

    def test_another_online_nodes_job_blocks_build_refresh_and_distribute(self):
        self.node(nodes={self.local(): "online", ELSEWHERE: "online"})
        self.job(ELSEWHERE)
        self.assertEqual(pk.other_job(), ELSEWHERE)
        rc, out = self.main("distribute")
        self.assertEqual(rc, 0)
        self.assertIn(f"an image job runs on {ELSEWHERE}", out)
        self.assertEqual(self.main("refresh")[0], 1)
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.assertEqual(pk.run_pipeline_locked(self.tree, "hello", datetime.datetime(2026, 10, 21, 3, 15), "",
                                                    pk.STATE), 1)
        self.assertIn(f"pipeline hello not started on {pk.here()}: an image job runs on {ELSEWHERE};", err.getvalue())
        self.assertTrue(any(not a and "pipeline hello not started" in t for a, t in self.posts),
                        "a routine notification")
        with open(os.path.join(self.clib, "run.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["node"], ELSEWHERE, "never overwritten by the refused job")

    def test_own_offline_or_old_jobs_dont_block_and_a_job_clears_its_mark(self):
        self.node(nodes={self.local(): "online", ELSEWHERE: "offline"})
        self.job(self.local())
        self.assertIsNone(pk.other_job())
        self.job(ELSEWHERE)
        self.assertIsNone(pk.other_job())
        self.node(nodes={self.local(): "online", ELSEWHERE: "online"})
        self.job(ELSEWHERE, age=pk.JOB_MAX + 60)   # past JOB_MAX, but its unit may still run: it got the lock at once
        self.assertEqual(pk.other_job(), ELSEWHERE)
        self.job(ELSEWHERE, age=pk.JOB_MAX + pk.LOCK_WAIT + 60)   # stopped, but its put-back may still run
        self.assertEqual(pk.other_job(), ELSEWHERE)
        self.job(ELSEWHERE, age=pk.JOB_MAX + pk.LOCK_WAIT + pk.STOP_LIMIT + 60)   # past both unit limits: stale
        self.assertIsNone(pk.other_job())
        os.remove(os.path.join(self.clib, "run.json"))
        self.main("distribute")
        self.assertFalse(os.path.exists(os.path.join(self.clib, "run.json")), "cleared after the job")

    def test_a_job_clears_only_its_own_mark(self):
        os.makedirs(self.clib, exist_ok=True)
        pk.mark_job("refresh")
        self.job(ELSEWHERE)                  # a takeover past job_stale_after() wrote its own mark meanwhile: it stays
        pk.clear_job()
        with open(os.path.join(self.clib, "run.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["node"], ELSEWHERE)
        pk.mark_job("refresh")
        pk.clear_job()
        self.assertFalse(os.path.exists(os.path.join(self.clib, "run.json")), "its own is removed")
        with open(os.path.join(self.clib, "run.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with mock.patch.object(sys, "stderr", io.StringIO()):
            pk.clear_job()
        self.assertTrue(os.path.exists(os.path.join(self.clib, "run.json")), "unreadable: left, it expires")

    def test_no_pvesh_counts_as_held(self):
        self.job(ELSEWHERE)
        with mock.patch.object(pk, "online_nodes", side_effect=FileNotFoundError("pvesh")):
            self.assertEqual(pk.other_job(), ELSEWHERE)

    def test_an_unreadable_job_mark_counts_as_held(self):
        os.makedirs(self.clib, exist_ok=True)
        with open(os.path.join(self.clib, "run.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIn("unreadable", pk.other_job())

    # --- manifests on every node

    def test_manifests_reach_every_node_once_hash_checked(self):
        self.node(nodes={self.local(): "online", ELSEWHERE: "online"})
        rdir = os.path.join(pk.LIB, "images", "hello")
        os.makedirs(rdir)
        for n in (1, 2):
            with open(os.path.join(rdir, f"1.0.0-{n}.json"), "w", encoding="utf-8") as fh:
                json.dump({"n": n}, fh)
        with open(os.path.join(rdir, "notes.txt"), "w", encoding="utf-8") as fh:
            fh.write("not a manifest")
        lines = []
        pk.sync_manifests(ELSEWHERE, self.local(), lines.append)
        remote = os.path.join(self.d, "nodes", ELSEWHERE, "lib", "images", "hello")
        self.assertEqual(sorted(os.listdir(remote)), ["1.0.0-1.json", "1.0.0-2.json"])
        with open(os.path.join(remote, "1.0.0-2.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"n": 2})
        self.assertEqual(len(lines), 2)
        lines.clear()
        pk.sync_manifests(ELSEWHERE, self.local(), lines.append)
        self.assertEqual(lines, [], "only missing ones are copied")
        pk.sync_manifests(self.local(), self.local(), lines.append)   # this node: nothing to do
        self.assertEqual(lines, [])

    def test_a_manifest_corrupted_in_transit_fails_that_node(self):
        self.node(nodes={self.local(): "online", ELSEWHERE: "online"}, corrupt=[ELSEWHERE])
        rdir = os.path.join(pk.LIB, "images", "hello")
        os.makedirs(rdir)
        with open(os.path.join(rdir, "1.0.0-1.json"), "w", encoding="utf-8") as fh:
            json.dump({"n": 1}, fh)
        with self.assertRaises(RuntimeError):
            pk.sync_manifests(ELSEWHERE, self.local(), lambda x: None)
        self.assertEqual(os.listdir(os.path.join(self.d, "nodes", ELSEWHERE, "lib", "images", "hello")), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
