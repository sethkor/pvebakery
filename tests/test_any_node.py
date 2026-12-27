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
import subprocess
import sys
import time
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, OTHER, pk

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

    def test_the_usage_text_puts_root_before_the_command(self):
        """--root is the main parser's: after the command, argparse refuses it."""
        lines = [x.strip() for x in pk.module("cli").__doc__.splitlines() if "--root DIR" in x]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(line.startswith("pvebakery [--root DIR] "), line)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            pk.main(["check", "--root", bakery.TREE])

    def test_a_site_config_gone_after_a_setup_fails_the_timers(self):
        """No site config, but the default state directory has pvebakery's state: the config was lost, not never
        written, so the unit fails rather than every build and refresh stopping quietly."""
        self.patch("CONFIG_FILE", None)
        os.makedirs(self.clib, exist_ok=True)
        for name in ("state.json", "guests.json"):
            path = os.path.join(self.clib, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write("{}\n")
            for cmd in ("daily", "summary"):
                with self.subTest(name=name, cmd=cmd):
                    rc, out = self.main(cmd)
                    self.assertEqual(rc, 1, out)
                    self.assertIn(f"no site config ({pk.CONFIG_DEFAULT}, {pk.CONFIG_OLD} or $PVEBAKERY_CONFIG): "
                                  f"not running {cmd}", out)
                    self.assertIn(path, out)
            os.remove(path)
        self.assertEqual(self.posts, [])
        self.assertNotIn("qm", self.calls())

    def test_a_guests_file_that_isnt_an_object_is_not_no_guests(self):
        """guests.json holding valid JSON of another shape was read as empty: a refresh then took every guest for one
        never made. No file at all still is: a first run."""
        path = pk.guests_path()
        self.assertEqual(pk.load_json(path), {})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for text in ("[]", "null", '"x"', "1"):
            with self.subTest(text=text):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                with self.assertRaisesRegex(ValueError, "guests.json: expected a JSON object"):
                    pk.refresh(bakery.tree(), "hello", NOW, mock.Mock())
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
        self.job(ELSEWHERE, age=pk.job_limit(True) + 60)   # stopped, but its put-back may still run
        self.assertEqual(pk.other_job(), ELSEWHERE)
        self.job(ELSEWHERE, age=pk.job_limit(True) + pk.STOP_LIMIT + 60)   # past both unit limits: stale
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
        os.remove(os.path.join(self.clib, "run.json"))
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
        with mock.patch.object(pk, "cluster_members", side_effect=FileNotFoundError("pvesh")):
            self.assertEqual(pk.other_job(), ELSEWHERE)

    def test_an_unreadable_job_mark_counts_as_held(self):
        os.makedirs(self.clib, exist_ok=True)
        with open(os.path.join(self.clib, "run.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIn("unreadable", pk.other_job())

    # --- several jobs in one record

    BOOT = "11111111-2222-3333-4444-555555555555"

    def entry(self, what, node=ELSEWHERE, age=60, **kw):
        recipe = what.removeprefix("build ") if what.startswith("build ") else None
        return {"node": node, "pid": 7, "proc": f"{self.BOOT} 7 99", "what": what, "recipe": recipe,
                "library": recipe is None, "started": time.time() - age, **kw}

    def jobs(self, *entries, **online):
        """run.json with <entries>; the nodes besides this one, online or offline."""
        os.makedirs(self.clib, exist_ok=True)
        self.node(nodes={self.local(): "online", **(online or {ELSEWHERE: "online"})})
        pk.write_json(pk.run_path(), {"jobs": list(entries)})

    def answers(self, text, rc=0):
        """What the other node says when asked about a job's process."""
        def run_on(node, argv, timeout=300, input=None):
            self.assertEqual((node, argv[0], argv[-1]), (ELSEWHERE, "cat", "/proc/7/stat"))
            if rc:
                raise subprocess.CalledProcessError(rc, argv, output=text, stderr="")
            return text
        self.patch("run_on", run_on)

    def stat(self, start=99, boot=None, name="python3"):
        return f"{boot or self.BOOT}\n7 ({name}) " + " ".join(["S", *["0"] * 18, str(start), "0", "0"]) + "\n"

    def test_what_a_nodes_answer_says_of_a_process(self):
        proc = f"{self.BOOT} 7 99"
        for text, want in ((self.stat(), "live"), (self.stat(name="a) b ("), "live"),
                           (self.stat(start=98), "dead"),                                   # its pid reused
                           (self.stat(boot=self.BOOT.replace("1", "9")), "dead"),           # the node restarted
                           (self.BOOT + "\n", "dead"),                                      # gone: cat's exit 1
                           ("", "unknown"), ("ssh: no route\n", "unknown"), (self.BOOT + "\n7 (x", "unknown")):
            with self.subTest(text=text):
                self.assertEqual(pk.proc_verdict(proc, text), want)

    def test_whether_a_job_still_runs(self):
        stale = pk.job_stale_after() + 60
        both, alone = {LOCAL, ELSEWHERE}, {LOCAL}
        mine = self.entry("refresh", LOCAL, proc=pk.queue_proc(os.getpid()), age=stale)
        cases = [(mine, both, "live", "however old"), (self.entry("refresh", LOCAL), both, "dead", "no such process"),
                 ({**self.entry("refresh", LOCAL), "proc": None}, both, "dead", "v0.14.0's here: the gate's to tell"),
                 ({**self.entry("refresh"), "proc": None}, both, "live", "v0.14.0's elsewhere"),
                 ({**self.entry("refresh", age=stale), "proc": None}, both, "dead", "and stale"),
                 (self.entry("refresh"), alone, "unknown", "offline"),
                 (self.entry("refresh", age=stale), alone, "dead", "offline and stale"),
                 (self.entry("refresh"), None, "unknown", "no list of nodes")]
        for e, online, want, why in cases:
            with self.subTest(why):
                self.assertEqual(pk.verdict(e, online), want)
        for text, rc, age, want in ((self.stat(), 0, stale, "live"), (self.BOOT + "\n", 1, 60, "dead"),
                                    ("", 255, 60, "unknown"), ("", 255, stale, "dead")):
            with self.subTest(text=text, rc=rc, age=age):
                self.answers(text, rc)
                self.assertEqual(pk.verdict(self.entry("refresh", age=age), both), want)

    def test_which_jobs_run_side_by_side(self):
        build, refresh = self.entry("build other"), self.entry("refresh")
        publishing, old = self.entry("build other", library=True), {**build, "proc": None}
        for e, recipe, library, clash in ((build, "hello", False, True), (build, None, True, False),
                                          (refresh, "hello", False, False), (refresh, None, True, True),
                                          (publishing, None, True, True), (publishing, "hello", False, True),
                                          (old, None, True, True), (old, "hello", False, True)):
            with self.subTest(e=e["what"], recipe=recipe, library=library):
                self.assertEqual(pk.conflict([e], recipe, library), e if clash else None)

    def test_a_refresh_runs_beside_another_nodes_build_and_a_build_doesnt(self):
        self.answers(self.stat())
        self.jobs(self.entry("build hello-files"))
        self.assertEqual(pk.mark_job("build hello", "hello"), ELSEWHERE)
        self.assertEqual(len(pk.run_entries()), 1, "the refused one isn't written")
        self.assertIsNone(pk.mark_job("refresh"))
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build hello-files", "refresh"])
        pk.clear_job()
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build hello-files"])

    def test_a_killed_job_elsewhere_stops_blocking_at_once(self):
        self.answers(self.BOOT + "\n", rc=1)
        self.jobs(self.entry("refresh"))
        self.assertIsNone(pk.mark_job("refresh"))
        self.assertEqual([e["node"] for e in pk.run_entries()], [LOCAL], "and its entry goes")

    def test_an_offline_nodes_job_doesnt_block_but_stays_recorded(self):
        self.answers("", 255)
        self.jobs(self.entry("build hello"), **{ELSEWHERE: "offline"})
        self.assertIsNone(pk.mark_job("build hello", "hello"))
        self.assertEqual([e["node"] for e in pk.run_entries()], [ELSEWHERE, LOCAL], "it may still run, cut off")

    def refused_beside(self, entry):
        """A build and a refresh are both refused beside <entry>, another node's, which stays."""
        self.assertEqual(pk.other_job(), ELSEWHERE)
        self.assertEqual(pk.mark_job("build hello", "hello"), ELSEWHERE)
        self.assertEqual(pk.run_entries(), [entry])

    def test_a_node_whose_pvestatd_is_silent_still_blocks(self):
        """/nodes calls it "unknown", but it's in the cluster."""
        job = self.entry("build hello-files")
        for text, rc in ((self.stat(), 0), ("", 255)):   # asked, or not to be reached
            with self.subTest(rc=rc):
                self.answers(text, rc)
                self.jobs(job, **{ELSEWHERE: "unknown"})
                self.assertEqual(pk.online_nodes(), ([LOCAL], [ELSEWHERE]))
                self.refused_beside(job)

    def test_a_job_blocks_until_stale_unless_its_node_is_down(self):
        job = self.entry("build hello-files")
        old = self.entry("build hello-files", age=pk.job_stale_after() + 60)
        self.answers("", 255)

        def unreadable():
            raise subprocess.CalledProcessError(2, ["pvesh"], stderr="ipcc_send_rec failed")
        for why, members in (("membership can't be read", unreadable), ("up", lambda: {LOCAL: True, ELSEWHERE: True}),
                             ("in no cluster: this node alone", lambda: {LOCAL: True})):
            with self.subTest(why):
                self.jobs(job)
                self.patch("cluster_members", members)
                self.refused_beside(job)
                self.jobs(old)
                self.assertIsNone(pk.other_job(), "and stale")
        self.patch("cluster_members", lambda: {LOCAL: True, ELSEWHERE: False})
        self.jobs(job)
        self.assertIsNone(pk.other_job(), "down")

    def test_a_node_that_is_down_is_asked_before_its_job_stops_blocking(self):
        job, key = self.entry("build hello-files"), pk.job_key
        self.answers(self.stat())
        self.jobs(job, **{ELSEWHERE: "offline"})
        self.assertEqual(pk.look([job]), (set(), set()))
        self.refused_beside(job)
        self.answers(self.BOOT + "\n", 1)
        self.assertEqual(pk.look([job]), ({key(job)}, set()), "it answers that the process is gone")
        self.answers("", 255)
        self.assertEqual(pk.look([job]), (set(), {key(job)}), "no answer")
        self.assertIsNone(pk.other_job())

    def membership(self, *states):
        """The cluster has ELSEWHERE up (True), down (False) or can't be read (None), one state a reading, the last for
        good; the clock moves only by sleeping. Returns the sleeps."""
        states, now, slept = list(states), [1000.0], []

        def members():
            up = states.pop(0) if len(states) > 1 else states[0]
            if up is None:
                raise subprocess.CalledProcessError(2, ["pvesh"], stderr="ipcc_send_rec failed")
            return {LOCAL: True, ELSEWHERE: up}

        def sleep(s):
            slept.append(s)
            now[0] += s
        self.patch("cluster_members", members)
        self.patch("DOWN_GRACE", 30)
        for name, stub in (("sleep", sleep), ("monotonic", lambda: now[0])):
            p = mock.patch.object(pk.time, name, stub)
            p.start()
            self.addCleanup(p.stop)
        self.pass_time = sleep
        return slept

    def refusing(self, *answers):
        """Its answers when asked, the last for good; returns the list of who was asked about."""
        answers, asked = list(answers), []

        def ask(e):
            asked.append(e["what"])
            return answers.pop(0) if len(answers) > 1 else answers[0]
        self.patch("ask_node", ask)
        return asked

    def test_a_pve_cluster_restart_doesnt_let_a_job_go(self):
        """The node leaves the cluster and refuses SSH for a few seconds, its job running on: asked again once back."""
        job = self.entry("build hello-files")
        for answers, want in ((("unknown", "live"), (set(), set())), (("unknown", "dead"), ({pk.job_key(job)}, set())),
                              (("unknown",), (set(), set()))):
            with self.subTest(answers=answers):
                slept = self.membership(False, False, False, True)
                asked = self.refusing(*answers)
                self.assertEqual(pk.look([job]), want)
                self.assertEqual((len(slept), len(asked)), (3, 2))
                self.assertEqual(pk.LONG_DOWN, {})

    def test_a_node_that_stays_down_is_waited_for_once(self):
        jobs = [self.entry("build hello-files"), self.entry("refresh", proc=f"{self.BOOT} 8 99")]
        gone = (set(), set(map(pk.job_key, jobs)))
        slept, asked = self.membership(False), self.refusing("unknown")
        self.assertEqual(pk.look(jobs), gone)
        self.assertEqual((sum(slept), len(asked)), (30, 1), "one wait for both")
        self.assertEqual(pk.look(jobs), gone)
        self.assertEqual((sum(slept), len(asked)), (30, 1), "known: neither asked nor waited for")
        self.pass_time(pk.DOWN_KNOWN + 1)
        slept.clear()
        self.assertEqual(pk.look(jobs), gone)
        self.assertEqual(sum(slept), 30, "it may have been back since")

    def test_a_node_seen_up_gets_its_grace_again(self):
        job = self.entry("build hello-files")
        slept = self.membership(False)
        self.refusing("unknown")
        self.assertEqual(pk.look([job])[1], {pk.job_key(job)})
        self.membership(True)
        self.assertEqual(pk.look([job]), (set(), set()), "up, and it doesn't answer: it blocks")
        slept = self.membership(False)
        self.assertEqual(pk.look([job])[1], {pk.job_key(job)})
        self.assertEqual(sum(slept), 30)

    def test_membership_that_cant_be_read_meanwhile_lets_no_job_go(self):
        self.membership(False, False, None)
        self.refusing("unknown")
        self.assertEqual(pk.look([self.entry("build hello-files")]), (set(), set()))
        self.assertEqual(pk.LONG_DOWN, {})

    def test_v0_14_0s_job_has_the_grace_too(self):
        old = {**self.entry("build hello-files"), "proc": None}
        for states, away in (((False, False, True), set()), ((False,), {pk.job_key(old)})):
            with self.subTest(states=states):
                slept = self.membership(*states)
                self.assertEqual(pk.look([old]), (set(), away))
                self.assertTrue(slept)

    def test_nothing_is_waited_for_when_no_job_would_go(self):
        slept = self.membership(False)
        self.refusing("live")
        self.assertEqual(pk.look([self.entry("refresh"), self.entry("refresh", LOCAL)])[1], set())
        self.assertEqual(slept, [])

    def test_a_node_that_doesnt_answer_is_asked_once_a_look(self):
        entries = [self.entry("build hello-files"), self.entry("refresh", proc=f"{self.BOOT} 8 99")]
        for state in ("offline", "online"):
            for answer, times in (("unknown", 1), ("live", 2)):
                with self.subTest(state=state, answer=answer):
                    asked = []
                    self.patch("LONG_DOWN", {})
                    self.patch("ask_node", lambda e, answer=answer, asked=asked: asked.append(e) or answer)
                    self.jobs(**{ELSEWHERE: state})
                    away = set(map(pk.job_key, entries)) if (state, answer) == ("offline", "unknown") else set()
                    self.assertEqual(pk.look(entries), (set(), away))
                    self.assertEqual(len(asked), times)

    def test_the_members_are_the_clusters_and_a_node_in_no_cluster_is_its_own(self):
        self.node(nodes={LOCAL: "online", ELSEWHERE: "unknown", "node4": "offline"})
        self.assertEqual(pk.cluster_members(), {LOCAL: True, ELSEWHERE: True, "node4": False})
        self.node(nodes={LOCAL: "online"})
        self.assertEqual(pk.cluster_members(), {LOCAL: True})
        self.assertIsNone(pk.mark_job("refresh"), "and runs its jobs")

    def test_a_job_that_came_between_the_look_and_the_write_is_seen(self):
        """Two nodes that both found nothing running: the second one's check is made again under the mutex."""
        self.answers(self.stat())
        self.jobs()
        real = pk.look

        def look(entries):
            got = real(entries)
            pk.write_json(pk.run_path(), {"jobs": [self.entry("refresh")]})
            return got
        self.patch("look", look)
        self.assertEqual(pk.mark_job("refresh"), ELSEWHERE)
        self.assertEqual([e["node"] for e in pk.run_entries()], [ELSEWHERE])

    def test_a_job_whose_entry_is_gone_is_superseded(self):
        os.makedirs(self.clib, exist_ok=True)
        with self.assertRaises(pk.Superseded):
            pk.name_parent("x.qcow2")
        pk.mark_job("build hello", "hello")
        pk.name_parent("x.qcow2")
        self.assertEqual([e["parent"] for e in pk.run_entries()], ["x.qcow2"])

    def test_who_holds_the_library_is_never_this_job_nor_one_that_only_waits(self):
        proc = pk.queue_proc(os.getpid())
        mine = self.entry("build hello", LOCAL, proc=proc, phase="publish", library=False)
        waits = self.entry("build hello-files", LOCAL, phase="publish", library=False)
        refresh, away = self.entry("refresh", LOCAL, proc=f"{self.BOOT} 8 99"), self.entry("refresh")
        for entries, here, anywhere in (
                ([mine], "an unmarked job", "an unmarked job"),
                ([mine, waits, refresh], "refresh since", "refresh since"),
                ([mine, waits], "build hello-files since", "build hello-files since"),
                ([mine, away], "an unmarked job", f"refresh on {ELSEWHERE} since")):
            with self.subTest(entries=[e["what"] for e in entries]):
                self.jobs(*entries)
                self.assertTrue(pk.lock_holder("library").startswith(here), pk.lock_holder("library"))
                got = pk.lock_holder("library", anywhere=True)
                self.assertTrue(got.startswith(anywhere), got)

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
