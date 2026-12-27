"""The line of jobs waiting for a lock (waiting.json: pvebakery.waiting, jobs.take_lock, jobs.finish_job): served in the
order they came, builds and refreshes each behind their own kind, one that gives up is started again when the lock
frees, and none is lost or run twice when a node restarts or loses the runner role. On a stub node
(bakery.BuildBase), where a started unit is a call in node.json's `started`; Overlap forks real processes and plays
systemd for them."""
import datetime
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, OTHER, pk

BUILD = "pvebakery@{}.service"
REFRESH = "pvebakery-refresh.service"
NAMED = f"refresh #{os.getpid()}"   # a refresh of guests by name
OPEN, SHUT = "00:00-23:59", "03:00-03:01"   # refreshWindows, at the time the fake clock below says (13:00 local)


class OldJob(pk.JobLock):
    """v0.14.0's job on this node: run.lock held exclusively, which keeps every job out. Freed as one that held both
    locks, so that whatever waited is started again."""

    def __init__(self):
        super().__init__()
        assert self.flock("run", fcntl.LOCK_EX), "held already"
        self.frees = {"build", "library"}

    def fileno(self):
        return self.files["run"].fileno()


class Base(bakery.BuildBase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.clib, exist_ok=True)
        self.patch("TREE", pk.TREE)   # main() sets it from --root
        self.patch("utc_now", lambda: datetime.datetime(2026, 10, 16, 3, 0, tzinfo=datetime.timezone.utc))
        # take_lock ignores SIGTERM once it gives up; its callers put their handler back, and so does each test here
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.other = subprocess.Popen(["sleep", "600"])   # a process that waits as another job
        self.addCleanup(self.end_other)

    def end_other(self):
        self.other.kill()
        self.other.wait()

    def entry(self, since, proc=None, **kw):
        return {"since": since, "node": LOCAL, "proc": proc, "windows": [], "restart": True, **kw}

    def line(self, **entries):
        """waiting.json: build_x=… is job "build x"."""
        pk.write_json(pk.queue_path(), {k.replace("_", " "): e for k, e in entries.items()})

    def read(self):
        return pk.load_json(pk.queue_path())

    def live(self):
        return pk.queue_proc(self.other.pid)

    def lock(self, job="build hello"):
        """<job>'s JobLock, nothing taken yet."""
        lock = pk.JobLock(job.removeprefix("build ") if job.startswith("build ") else None)
        self.addCleanup(lock.__exit__)
        return lock

    def held(self):
        lock = OldJob()
        self.addCleanup(lock.__exit__)
        return lock

    def take(self, job="build hello", lock=None, **kw):
        """take_lock, its stderr in self.err; the lock is freed again unless the caller gives its <lock>."""
        self.err, f = io.StringIO(), lock or self.lock(job)
        try:
            with mock.patch.object(sys, "stderr", self.err), redirect_stdout(self.err):
                return pk.take_lock(f, job, job, **kw)
        finally:
            if not lock:
                f.__exit__()

    def finish(self, lock, done=None):
        self.err = io.StringIO()
        with mock.patch.object(sys, "stderr", self.err), redirect_stdout(self.err):
            pk.finish_job(lock, done)

    def started(self):
        return self.node().get("started", [])


class Line(Base):
    def test_a_build_that_gives_up_is_started_when_the_lock_frees(self):
        holder = self.held()
        self.patch("LOCK_WAIT", 0)
        self.assertIn("still locked after 0 s", self.take())
        e = self.read()["build hello"]
        self.assertIsNone(e["proc"], "nothing waits as it now")
        self.assertEqual(len(self.posts), 1)
        self.assertIn("in line, and starts when the lock is free", self.posts[0][1])
        self.finish(holder)
        self.assertEqual(self.started(), [BUILD.format("hello")], "once, though the line is looked at twice")
        self.patch("LOCK_WAIT", 1800)
        lock = self.lock()
        self.assertIsNone(self.take(lock=lock), "its unit gets the lock")
        self.assertEqual(self.read(), {}, "and leaves the line")
        self.finish(lock, "build hello")
        self.assertEqual(self.started(), [BUILD.format("hello")], "not run twice")

    def test_it_keeps_its_place_when_it_waits_again(self):
        self.held()
        self.patch("LOCK_WAIT", 0)
        self.line(build_hello=self.entry(100.0, starting=time.time()))
        self.take()
        e = self.read()["build hello"]
        self.assertEqual(e["since"], 100.0)
        self.assertNotIn("starting", e)

    def test_the_first_to_come_goes_first(self):
        self.patch("LOCK_WAIT", 0)
        self.line(build_first=self.entry(1.0, self.live()))
        why = self.take()   # the lock is free, but another process has waited longer
        self.assertIn("not its turn after 0 s: build first goes first", why)
        self.end_other()    # it died: its place holds nobody up
        self.assertIsNone(self.take())
        self.assertIn("build first", self.read(), "but isn't lost")

    def test_one_just_started_again_goes_first_until_it_should_have_come(self):
        self.line(build_first=self.entry(1.0, starting=time.time()))
        self.assertEqual(pk.queue_ahead("build hello"), "build first")
        self.line(build_first=self.entry(1.0, starting=time.time() - pk.START_GRACE - 1))
        self.assertIsNone(pk.queue_ahead("build hello"))
        self.line(build_first=self.entry(1.0, starting=time.time() + 9999))
        self.assertIsNone(pk.queue_ahead("build hello"), "a clock put back holds nobody up")

    def test_a_refresh_goes_first_only_while_a_window_is_open(self):
        for window, first in ((OPEN, "refresh"), (SHUT, "build hello")):
            self.line(build_hello=self.entry(1.0), refresh=self.entry(2.0, windows=[window]))
            self.assertEqual(pk.queue_order(pk.queue_read())[0], first, window)

    def test_a_job_already_waited_for_by_another_process_doesnt_run_too(self):
        self.line(build_hello=self.entry(1.0, self.live()))
        self.assertIn(f"process {self.other.pid} already waits", self.take())
        self.assertEqual(self.read()["build hello"]["proc"], self.live(), "the other's place is untouched")
        self.assertFalse(os.path.exists(os.path.join(self.clib, "run.json")))

    def test_the_lock_freed_as_it_gave_up_is_taken(self):
        holder = self.held()
        self.patch("LOCK_WAIT", 0)
        self.patch("slack", lambda text, alert: fcntl.flock(holder, fcntl.LOCK_UN) or True)
        self.assertIsNone(self.take())
        self.assertEqual(self.read(), {})

    def test_the_lock_freed_as_it_gave_up_but_its_unit_already_started(self):
        holder = self.held()
        self.patch("LOCK_WAIT", 0)
        real = pk.queue_give_up

        def give_up(key):
            real(key)
            pk.finish_job(holder)
        self.patch("queue_give_up", give_up)
        self.assertIsNotNone(self.take(), "the unit runs it, not this process too")
        self.assertEqual(self.started(), [BUILD.format("hello")])
        self.assertIn("starting", self.read()["build hello"])

    def test_a_restart_as_it_gives_up_posts_no_false_stop(self):
        """A job that finishes just then restarts this one's unit while its process still exits: the restart's SIGTERM
        is no "systemd stopped the run" alert, and the caller's handler comes back."""
        before = signal.getsignal(signal.SIGTERM)
        real = pk.take_lock

        def then_restarted(*a, **kw):
            why = real(*a, **kw)
            self.assertIsNotNone(why)
            signal.raise_signal(signal.SIGTERM)
            return why
        self.held()
        self.patch("LOCK_WAIT", 0)
        self.patch("take_lock", then_restarted)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertEqual([a for a, _ in self.posts], [False], "the notice that it gave up, and no alert")
        self.assertIn("build hello", self.read(), "still in line")
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_job_displaced_as_it_gave_up_ignores_the_restarts_stop_too(self):
        holder = self.held()
        self.patch("LOCK_WAIT", 0)
        real = pk.queue_give_up

        def give_up(key):
            real(key)
            pk.finish_job(holder)
        self.patch("queue_give_up", give_up)
        signal.signal(signal.SIGTERM, pk.stopped)
        self.assertIsNotNone(self.take())
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_a_restarts_stop_during_the_last_try_keeps_the_place_and_says_nothing_false(self):
        self.held()
        self.patch("LOCK_WAIT", 0)
        real = pk.queue_give_up

        def give_up(key):
            real(key)
            self.patch("queue_ahead", lambda *a: signal.raise_signal(signal.SIGTERM))   # try_lock's first step
        self.patch("queue_give_up", give_up)
        signal.signal(signal.SIGTERM, pk.stopped)
        self.assertIsNotNone(self.take())
        self.assertNotIn("left the line", self.err.getvalue())
        self.assertEqual(len(self.posts), 1, "the notice that it gave up")
        self.assertIn("build hello", self.read(), "still in line")

    def test_a_job_that_gets_the_lock_can_still_be_stopped(self):
        signal.signal(signal.SIGTERM, pk.stopped)
        self.assertIsNone(self.take())
        self.assertIs(signal.getsignal(signal.SIGTERM), pk.stopped)

    def test_a_job_no_unit_can_repeat_only_holds_a_place(self):
        holder = self.held()
        self.patch("LOCK_WAIT", 0)
        self.take("refresh", restart=False)
        self.assertEqual(self.read(), {})
        self.assertNotIn("in line", self.posts[0][1])
        self.line(**{"refresh #1": self.entry(1.0, "gone 1 1", restart=False)})   # its process was killed
        self.finish(holder)
        self.assertEqual((self.started(), self.read()), ([], {}))

    def test_another_tree_or_state_isnt_the_units_job(self):
        self.patch("TREE", os.path.abspath(pk.CFG["tree"]))
        self.assertTrue(pk.repeatable(pk.STATE))
        self.assertFalse(pk.repeatable("/tmp/other.json"))
        self.patch("TREE", "/somewhere/else")
        self.assertFalse(pk.repeatable())

    def test_an_operators_stop_leaves_the_line_and_a_shutdown_doesnt(self):
        self.held()
        for system, stays in (("running", False), ("degraded", False), ("stopping", True), ("", True)):
            self.node(system=system)
            pk.queue_drop("build hello")
            before = signal.signal(signal.SIGTERM, pk.stopped)
            try:
                with mock.patch.object(pk.time, "sleep", lambda s: signal.raise_signal(signal.SIGTERM)):
                    self.assertIn("systemd stopped it", self.take())
            finally:
                signal.signal(signal.SIGTERM, before)
            self.assertEqual("build hello" in self.read(), stays, system)

    def test_ctrl_c_leaves_the_line(self):
        self.held()
        with mock.patch.object(pk.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.take()
        self.assertEqual(self.read(), {})

    def test_the_same_job_asked_for_while_it_ran_isnt_run_again(self):
        lock = self.held()
        self.line(build_hello=self.entry(1.0), build_other=self.entry(2.0))
        self.finish(lock, "build hello")
        self.assertEqual(self.started(), [BUILD.format("other")])

    def test_a_unit_that_doesnt_start_stays_in_line_and_holds_nobody_up(self):
        self.line(build_hello=self.entry(1.0))
        with mock.patch.object(pk, "SYSTEMCTL", "/nonexistent"):
            self.finish(self.held())
        self.assertIn("wasn't started", self.err.getvalue())
        self.assertNotIn("starting", self.read()["build hello"])

    def test_a_unit_that_never_took_its_place_is_left_to_the_daily_run(self):
        self.line(build_hello=self.entry(1.0, starting=time.time() - pk.START_GRACE - 1))
        self.finish(self.held())
        self.assertEqual(self.started(), [])
        self.assertEqual(self.daily(), [BUILD.format("hello"), REFRESH])

    def test_the_same_job_giving_up_between_the_two_looks_isnt_run_again(self):
        real, looks = pk.start_waiting, []

        def look(*a, **kw):
            if looks:
                self.line(build_hello=self.entry(1.0))
            looks.append(1)
            return real(*a, **kw)
        self.patch("start_waiting", look)
        self.finish(self.held(), "build hello")
        self.assertEqual((len(looks), self.started(), self.read()), (2, [], {}))

    def test_the_same_job_goes_from_the_line_before_its_mark_does(self):
        """Else a build that ends in between would start this one's unit, still active."""
        self.line(build_hello=self.entry(1.0))
        real, seen = pk.clear_job, []
        self.patch("clear_job", lambda: seen.append(self.read()) or real())
        self.finish(self.held(), "build hello")
        self.assertEqual((seen, self.started()), ([{}], []))

    def test_proc_says_dead_only_when_it_answers(self):
        real, me = open, pk.queue_proc(os.getpid())
        self.assertEqual(pk.proc_here(me), "live")
        for path, e, want in (("stat", PermissionError(13, "no"), "unknown"),
                              ("stat", OSError(24, "too many"), "unknown"),
                              ("boot_id", FileNotFoundError(2, "no /proc"), "unknown"),
                              ("stat", FileNotFoundError(2, "none"), "dead"),
                              ("stat", ProcessLookupError(3, "ended"), "dead")):
            def fails(f, *a, path=path, e=e, **kw):
                if str(f).endswith(path):
                    raise e
                return real(f, *a, **kw)
            with self.subTest(path=path, e=e), \
                    mock.patch.object(pk.module("waiting"), "open", fails, create=True):
                self.assertEqual(pk.proc_here(me), want)

    def test_a_line_that_isnt_json_keeps_no_job_from_running(self):
        bad = [{"since": "z"}, {"since": 1e99}, {"since": 1, "windows": ["x"]}, {"since": 1, "windows": 5},
               {"since": 1, "windows": [5]}, {"since": 1, "starting": "x"}, 3]
        for text in ("{", "[]", *(json.dumps({"build x": e}) for e in bad)):
            with open(pk.queue_path(), "w", encoding="utf-8") as f:
                f.write(text)
            self.assertIsNone(self.take(), text)

    def test_without_quorum_nothing_runs(self):
        self.held()
        self.patch("LOCK_WAIT", 0)
        with mock.patch.object(pk, "write_json", side_effect=OSError("Read-only file system")):
            self.assertIn("still locked", self.take())
        self.assertIn("waits without a place in line", self.err.getvalue())

    # ---- a node that restarts, or loses the runner role

    def test_a_job_waiting_when_its_node_restarted_is_started_once(self):
        self.line(build_hello=self.entry(1.0, f"another-boot {self.other.pid} 1"))
        self.finish(self.held())
        self.assertEqual(self.started(), [BUILD.format("hello")])

    def test_a_job_that_waited_doesnt_run_once_another_node_is_the_runner(self):
        holder = self.held()

        def moved(seconds):
            self.patch("RUNNER_NODE", OTHER)
            fcntl.flock(holder, fcntl.LOCK_UN)
        with mock.patch.object(pk.time, "sleep", moved):
            self.assertIn(f"{OTHER} is the runner", self.take())
        self.assertIn("build hello", self.read(), "the new runner's to start")
        self.finish(self.held())
        self.assertEqual(self.started(), [], "not from here")

    def test_a_job_the_new_runner_took_over_doesnt_run_here_too(self):
        for after in ({}, {"build_hello": self.entry(1.0, "b 1 1", node=OTHER)}):   # it ran there, or waits there
            holder = self.held()

            def taken(seconds, after=after, holder=holder):
                self.line(**after)
                fcntl.flock(holder, fcntl.LOCK_UN)
            with mock.patch.object(pk.time, "sleep", taken):
                self.assertIn("another run of it took its place", self.take())
            self.assertEqual(self.read(), {k.replace("_", " "): e for k, e in after.items()})

    def test_another_nodes_waiting_job_is_the_runners_to_start(self):
        self.line(build_hello=self.entry(1.0, self.live(), node=OTHER))
        self.finish(self.held())
        self.assertEqual(self.started(), [BUILD.format("hello")])

    # ---- the daily run, the dry run and the summary

    def daily(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            pk.daily(self.tree, NOW)
        return self.started()

    def test_the_daily_run_starts_what_waits_once_and_first(self):
        self.line(refresh=self.entry(1.0), build_hello=self.entry(2.0))
        self.assertEqual(self.daily(), [REFRESH, BUILD.format("hello")])

    def test_the_daily_run_drops_a_build_no_longer_due(self):
        self.line(build_gone=self.entry(1.0), build_hello=self.entry(2.0))
        with mock.patch.object(pk, "plan", lambda *a: [("hello", "up to date", ["x"])]):
            self.assertEqual(self.daily(), [REFRESH])
        self.assertEqual(self.read(), {})

    def test_a_disabled_pipelines_build_leaves_the_line(self):
        self.tree["pipelines"]["hello"]["enabled"] = False   # the only one: none is enabled
        self.line(build_hello=self.entry(1.0))
        self.assertEqual(self.daily(), [REFRESH])
        self.assertEqual(self.read(), {})
        self.line(build_hello=self.entry(1.0))   # or when its unit is started first
        self.assertEqual(self.run_it()[0], 1)
        self.assertEqual(self.read(), {})

    def test_a_disabled_pipeline_with_another_state_or_tree_leaves_the_clusters_line_alone(self):
        self.tree["pipelines"]["hello"]["enabled"] = False
        self.line(build_hello=self.entry(1.0))
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(pk.run_pipeline(self.tree, "hello", NOW, state_path=os.path.join(self.d, "o.json")), 1)
        self.assertIn("build hello", self.read(), "another --state")
        self.patch("TREE", "/somewhere/else")
        self.assertEqual(self.run_it()[0], 1)
        self.assertIn("build hello", self.read(), "another --root")

    def test_the_daily_run_keeps_a_build_whose_source_is_down(self):
        self.line(build_hello=self.entry(2.0))
        with mock.patch.object(pk, "plan", lambda *a: [("hello", "waiting", ["x"])]):
            self.assertEqual(self.daily(), [REFRESH])
        self.assertIn("build hello", self.read())

    def test_a_running_job_is_never_started_again_over_itself(self):
        self.line(build_hello=self.entry(1.0))
        pk.write_json(os.path.join(self.clib, "run.json"),
                      {"node": LOCAL, "pid": self.other.pid, "what": "build hello", "started": time.time()})
        self.assertEqual(pk.queue_start(), [])
        self.end_other()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.queue_start(), ["build hello"], "a mark whose process is gone is no running job")

    def test_the_dry_run_and_the_summary_say_what_waits(self):
        at = datetime.datetime(2026, 10, 16, 1, 5, tzinfo=datetime.timezone.utc).timestamp()
        self.line(build_hello=self.entry(at), refresh=self.entry(at + 60))
        src = os.path.join(self.d, "src.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump(bakery.SOURCES, f)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", io.StringIO()):
            rc = pk.main(["--root", bakery.TREE, "run", "--dry-run", "--state", pk.STATE, "--sources-file", src])
            text = pk.summary(self.tree, NOW)
        self.assertEqual(rc, 0)
        self.assertRegex(out.getvalue(), r"pipeline hello: .+, waiting for the lock since 2026-10-16T01:05Z: ")
        self.assertIn("guest refresh: waiting for the lock since 2026-10-16T01:06Z", out.getvalue())
        self.assertIn("• build hello: waiting for the lock since 2026-10-16T01:05Z", text)


class Kinds(Base):
    """Builds and refreshes wait for different locks."""

    def running(self, what, **kw):
        """run.json: another live process's job on this node."""
        e = {"node": LOCAL, "pid": self.other.pid, "proc": self.live(), "what": what, "library": False,
             "recipe": what.removeprefix("build ") if what.startswith("build ") else None, "started": time.time(), **kw}
        pk.write_json(pk.run_path(), {"jobs": [e]})

    def test_a_refresh_runs_beside_a_build(self):
        build = self.lock("build other")
        self.assertTrue(build.take())
        self.running("build other")
        self.assertIsNone(self.take("refresh"))
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build other", "refresh"])
        pk.clear_job()
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build other"], "only its own entry goes")

    def test_a_second_of_a_kind_waits(self):
        self.patch("LOCK_WAIT", 0)
        for job, other in (("build hello", "build other"), ("refresh", NAMED)):
            first = self.lock(job)
            self.assertTrue(first.take())
            self.assertIn("still locked after 0 s", self.take(other))
            first.free()
            self.assertIsNone(self.take(other))
            pk.clear_job()

    def test_only_the_kind_that_was_freed_is_started_again(self):
        for job, want in (("build other", [BUILD.format("hello")]), (NAMED, [REFRESH])):
            self.node(started=[])
            self.line(build_hello=self.entry(1.0), refresh=self.entry(2.0))
            lock = self.lock(job)
            self.assertTrue(lock.take())
            self.finish(lock)
            self.assertEqual(self.started(), want, job)

    def test_a_kind_waits_only_behind_its_own(self):
        self.line(refresh=self.entry(1.0, self.live()), build_other=self.entry(2.0, self.live()))
        self.assertEqual(pk.queue_ahead("build hello"), "build other")
        self.assertEqual(pk.queue_ahead(NAMED), "refresh")
        self.line(refresh=self.entry(1.0, self.live()))
        self.assertIsNone(pk.queue_ahead("build hello"))

    def test_a_refresh_lets_a_build_that_waits_to_publish_go_first(self):
        self.patch("LOCK_WAIT", 0)
        self.running("build other", phase="publish")
        self.assertIn("by build other since", self.take("refresh"))
        self.running("build other")
        self.assertIsNone(self.take("refresh"), "one still building is no reason to wait")
        pk.clear_job()
        self.running("build other", phase="publish")
        self.end_other()
        self.assertIsNone(self.take("refresh"), "nor is one that died")

    def test_a_job_that_let_go_of_its_lock_but_still_lives_blocks_nobody(self):
        """It was stopped as it cleared its entry, say, and is still posting: the lock is what counts on this node."""
        for left, takes in (("build other", ["build hello"]), ("refresh", [NAMED])):
            for job in takes:
                self.running(left, library=left == "refresh")
                self.assertIsNone(self.take(job), f"{job} after {left}")
                self.assertEqual([e["what"] for e in pk.run_entries()], [job])
                pk.clear_job()
        self.running("build other", library=True, phase="publish")   # one that published
        for job in ("refresh", "build hello"):
            self.assertIsNone(self.take(job), job)
            pk.clear_job()

    def test_a_stop_as_a_job_ends_still_frees_the_lock_and_starts_the_line(self):
        self.line(build_hello=self.entry(1.0))
        lock = self.lock("build other")
        self.assertTrue(lock.take())
        self.patch("clear_job", mock.Mock(side_effect=pk.BuildFailed("stopped", "signal 15", "stop")))
        with self.assertRaises(pk.BuildFailed):
            self.finish(lock)
        self.assertEqual(self.started(), [BUILD.format("hello")])
        self.assertTrue(self.lock("build hello").take(), "free")

    def test_v0_14_0s_job_keeps_every_kind_out_and_is_kept_out_by_any(self):
        self.patch("LOCK_WAIT", 0)
        old = self.held()
        self.assertIsNotNone(self.take())
        self.assertIsNotNone(self.take("refresh"))
        old.free()
        for job in ("build hello", "refresh"):
            lock = self.lock(job)
            self.assertTrue(lock.take())
            with open(os.path.join(pk.LIB, "run.lock"), "w") as f, self.assertRaises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)   # how that release, and purge, ask
            lock.free()


class Overlap(Base):
    """Real processes on the real locks, each giving up long before the one before it is done."""

    def job(self, name):
        """Fork a process that is job <name>'s unit: it takes the lock, works for 1.5 s and notes its name."""
        pid = os.fork()
        if pid:
            self.pids.append(pid)
            return
        try:
            sys.stderr = sys.stdout = io.StringIO()
            with pk.JobLock(name.partition(" ")[2] or None) as lock:
                if pk.take_lock(lock, name, name) is None:
                    with open(self.ran, "a", encoding="utf-8") as f:
                        f.write(name + "\n")
                    with open(self.ran + ".spans", "a", encoding="utf-8") as f:
                        f.write("+")
                        f.flush()
                        time.sleep(1.5)
                        f.write("-")
                    pk.finish_job(lock, name)
        finally:
            os._exit(0)

    def systemd(self):
        """Fork a job for each unit asked for since the last look."""
        units = self.started()[self.seen:]
        self.seen += len(units)
        for u in units:
            self.job("refresh" if u == REFRESH else "build " + u.partition("@")[2].removesuffix(".service"))

    def run_all(self, names):
        """Each of <names>'s jobs, 0.1 s apart, until every one has run; the order they ran in."""
        self.patch("LOCK_WAIT", 0.2)
        self.patch("LOCK_POLL", 0.02)
        self.patch("MUTEX_POLL", 0.01)
        self.ran, self.pids, self.seen = os.path.join(self.d, "ran"), [], 0
        for n in names:
            self.job(n)
            time.sleep(0.1)
        end = time.monotonic() + 30
        ran = []
        while len(ran) < len(names) and time.monotonic() < end:
            self.systemd()
            time.sleep(0.05)
            if os.path.exists(self.ran):
                with open(self.ran, encoding="utf-8") as f:
                    ran = f.read().split("\n")[:-1]
        time.sleep(2)   # the last one finishes; anything started twice would show
        self.systemd()
        for pid in self.pids:
            os.waitpid(pid, 0)
        self.assertEqual(self.read(), {})
        with open(self.ran, encoding="utf-8") as f:
            return f.read().split("\n")[:-1]

    def test_two_builds_run_in_order_and_a_refresh_beside_the_first(self):
        self.assertEqual(self.run_all(["build one", "build two", "refresh"]), ["build one", "refresh", "build two"])
        self.assertGreaterEqual(self.seen, 1, "the second build gave up and was started again")

    def test_two_builds_at_once_and_the_third_after_one_of_them(self):
        self.patch("MAX_BUILDS", 2)
        self.assertEqual(self.run_all(["build one", "build two", "build three"]),
                         ["build one", "build two", "build three"])
        self.assertGreaterEqual(self.seen, 1, "the third gave up and was started again")
        with open(self.ran + ".spans", encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("++-"), "two at once, never three")


if __name__ == "__main__":
    unittest.main()
