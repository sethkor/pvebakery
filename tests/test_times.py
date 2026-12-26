"""Times are UTC with a Z (pvebakery.times); a stored value without a zone, from before, is the node's local time (TZ is
ten hours east of UTC here). NOW is 12:00 local, 02:00Z. Covers the state, the dry run's text, back-offs,
the newest-first order of manifests, a source's down time, refreshWindow and the once-a-day warnings."""
import datetime
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout

import bakery
from bakery import NOW, SOURCES, pk


class UtcTimes(unittest.TestCase):
    def utc(self, *a):
        return datetime.datetime(*a, tzinfo=datetime.timezone.utc)

    def setUp(self):
        self.tree = bakery.build_tree()

    def plan(self, state, now):
        (_, decision, reasons), = pk.plan(self.tree, state, SOURCES, now)
        return decision, "; ".join(reasons)

    def test_a_recorded_failure_and_a_log_line_are_utc_with_a_z(self):
        log = types.SimpleNamespace(line=lambda text: None, file_line=lambda text: None)
        for now in (NOW, self.utc(2026, 10, 16, 2, 0)):   # a naive now is the node's local time
            state = {}
            pk.record_failure(state, "hello", {"recipe": "hello/1.0.0"}, {}, {}, now,
                              pk.BuildFailed("build", "x", "detail"), log)
            self.assertEqual(state["hello"]["failed"]["at"], "2026-10-16T02:00Z", now)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        before = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M")
        with redirect_stdout(io.StringIO()):
            pk.Log(d).line("hello")
        after = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M")
        with open(os.path.join(d, "run.log"), encoding="utf-8") as f:
            line = f.read()
        self.assertRegex(line, r"^\d\d:\d\d:\d\dZ hello\n$")
        self.assertIn(line[:5], (before, after), "the UTC time, not the local one 10 h on")
        self.assertEqual(pk.stamp(NOW, "%H:%M"), "02:00Z")

    def test_an_old_local_value_reads_as_the_nodes_local_time(self):
        old, new = "2026-11-26T08:13", "2026-11-25T22:13Z"   # the same instant: 08:13 at +10:00 is 22:13Z
        self.assertEqual(pk.read_time(old), self.utc(2026, 11, 25, 22, 13))
        self.assertEqual(pk.read_time(new), pk.read_time(old))
        self.assertEqual(pk.read_time("2026-11-25T22:13+00:00"), pk.read_time(old))
        self.assertEqual(pk.shown_time(old), new, "shown converted")
        self.assertEqual(pk.shown_time(new), new)
        self.assertEqual(pk.shown_time("yesterday"), "yesterday", "not a time: as it is")
        self.assertEqual(pk.shown_time(None), "None")
        self.assertEqual(pk.shown_time("0001-01-01T00:00"), "0001-01-01T00:00", "past the limits in UTC: as it is")
        self.assertEqual(pk.time_key("0001-01-01T00:00"), pk.OLDEST)
        for bad in ("yesterday", None, 5, "0001-01-01T00:00"):
            with self.assertRaises((TypeError, ValueError)):
                pk.read_time(bad)

    def test_the_dry_runs_built_text_is_utc(self):
        now = datetime.datetime(2026, 11, 26, 9, 0)
        rec = {"recipe": "hello/1.0.0", "sources": {"debian-13-genericcloud": "20261015-2632"}}
        for built in ("2026-11-26T08:13", "2026-11-25T22:13Z"):
            self.assertEqual(self.plan({"hello": dict(rec, built=built)}, now),
                             ("up to date", "recipe hello/1.0.0, built 2026-11-25T22:13Z"), built)
        failed = {"hello": {"failed": {"recipe": "hello/1.0.0", "sources": {"debian-13-genericcloud": "20261015-2632"},
                                       "at": "2026-11-26T08:13", "stage": "build x"}}}
        self.assertIn("last build failed at 2026-11-25T22:13Z (build x)", self.plan(failed, now)[1])

    def test_old_and_new_back_offs_end_at_the_same_instant(self):
        # 09:00 local is 23:00Z the day before: either way the back-off ends at 15:00 local, 05:00Z
        for at in ("2026-10-16T09:00", "2026-10-15T23:00Z"):
            state = {"hello": {"backoff": {"at": at, "stage": "setup free space"}}}
            for before, after in ((datetime.datetime(2026, 10, 16, 14, 59), datetime.datetime(2026, 10, 16, 15, 0)),
                                  (self.utc(2026, 10, 16, 4, 59), self.utc(2026, 10, 16, 5, 0))):
                d, r = self.plan(state, before)
                self.assertEqual(d, "backing off", (at, before))
                self.assertIn("setup failed at 2026-10-15T23:00Z (setup free space); due again from "
                              "2026-10-16T05:00Z", r)
                self.assertEqual(self.plan(state, after)[0], "build", (at, after))

    def test_save_state_keeps_old_and_new_back_offs_by_the_same_rule(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        state = {"old": {"backoff": {"at": "2026-10-16T09:00", "stage": "setup parent"}},
                 "new": {"backoff": {"at": "2026-10-15T23:00Z", "stage": "setup parent"}}}
        pk.save_state(path, state, self.utc(2026, 10, 16, 4, 59))
        self.assertEqual(sorted(pk.load_state(path)), ["new", "old"], "both still running")
        pk.save_state(path, state, datetime.datetime(2026, 10, 16, 15, 0))
        self.assertEqual(pk.load_state(path), {}, "both over at 15:00 local, 05:00Z")

    def test_the_age_counts_from_the_instant_whichever_the_form(self):
        # 2026-09-16T11:00 local is 01:00Z; 30 days on is 2026-10-16T01:00Z, an hour before NOW (02:00Z). Read as UTC by
        # mistake it would be 29 days and not due.
        rec = {"recipe": "hello/1.0.0", "sources": {"debian-13-genericcloud": "20261015-2632"}}
        for built in ("2026-09-16T11:00", "2026-09-16T01:00Z"):
            for now in (NOW, self.utc(2026, 10, 16, 2, 0)):
                self.assertEqual(self.plan({"hello": dict(rec, built=built)}, now),
                                 ("build", "last build 30 days ago (max 30)"), (built, now))

    def test_newest_built_first_across_old_and_new_values(self):
        # build 1's old local value sorts last as text ("2026-10-16T09:30" > "2026-10-16T00:00Z") but is the oldest
        lib = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, lib)
        mdir = os.path.join(lib, "images", "hello-ct")
        os.makedirs(mdir)
        for n, at in ((1, "2026-10-16T09:30"), (2, "2026-10-15T23:40Z"), (3, "2026-10-15T23:50Z"),
                      (4, "2026-10-16T00:00Z"), (5, None)):
            f = f"img-hello-ct-1.0.0-{n}.tar.zst"
            with open(os.path.join(mdir, f"1.0.0-{n}.json"), "w", encoding="utf-8") as fh:
                json.dump({"file": f, **({"created": at} if at else {})}, fh)
        bakery.patch(self, "LIB", lib)
        ms = pk.newest_manifests(self.tree)["hello-ct"]
        self.assertEqual([m["file"].split("-")[-1] for m in ms], [f"{n}.tar.zst" for n in (4, 3, 2, 1, 5)],
                         "by instant, and one without a time last")

    def test_a_source_is_down_by_the_instant_whichever_the_form(self):
        # 03:04 local is 17:04Z the day before; the second day's first run (02:15 local) is 47 h 11 min on
        for last in ("2026-10-16T03:04", "2026-10-15T17:04Z"):
            for now in (datetime.datetime(2026, 10, 18, 2, 15), self.utc(2026, 10, 17, 16, 15)):
                self.assertTrue(pk.down_long_enough(last, now), (last, now))
            self.assertFalse(pk.down_long_enough(last, self.utc(2026, 10, 17, 16, 3)), last)

    def test_refresh_window_is_the_nodes_local_time(self):
        self.assertTrue(pk.in_window("03:00-04:00", self.utc(2026, 10, 16, 17, 30)), "17:30Z is 03:30 at +10:00")
        self.assertFalse(pk.in_window("03:00-04:00", self.utc(2026, 10, 16, 3, 30)), "03:30Z is 13:30 at +10:00")
        self.assertTrue(pk.in_window("03:00-04:00", datetime.datetime(2026, 10, 17, 3, 30)), "naive: local already")
        self.assertTrue(pk.in_window("23:00-01:00", self.utc(2026, 10, 16, 14, 30)), "00:30 local, wrapping")

    def test_once_a_day_is_the_nodes_calendar_day(self):
        rec, posts = {}, []
        bakery.patch(self, "slack", lambda text, alert: pk.journal(text) or posts.append(text))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertTrue(pk.warn_once(rec, "k", self.utc(2026, 10, 16, 16, 15), "x"))   # 02:15 on the 17th
        self.assertEqual(err.getvalue(), "pvebakery: x\n", "the journal has it, once")
        self.assertEqual(rec["alerted"]["k"], "2026-10-17")
        self.assertFalse(pk.warn_once(rec, "k", datetime.datetime(2026, 10, 17, 23, 0), "x"), "same local day")
        self.assertTrue(pk.warn_once(rec, "k", self.utc(2026, 10, 17, 14, 0), "x"), "00:00 on the 18th")
        self.assertEqual(len(posts), 2)

    def test_state_takes_utc_and_old_local_values_but_no_other_offset(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        good = {"a": {"recipe": "hello/1.0.0", "sources": {}, "built": "2026-11-25T22:13Z"},
                "b": {"recipe": "hello/1.0.0", "sources": {}, "built": "2026-11-26T08:13",
                      "failed": {"recipe": "hello/1.0.0", "sources": {}, "at": "2026-11-25T23:00Z", "stage": "x"}},
                "c": {"recipe": "hello/1.0.0", "sources": {}, "built": "2026-11-25T22:13+00:00"}}
        pk.write_json(path, good)
        pk.write_json(os.path.join(d, "backoff.json"), {"a": {"at": "2026-11-25T23:00Z", "stage": "setup parent"}})
        state = pk.load_state(path)
        self.assertEqual(state["a"]["backoff"]["at"], "2026-11-25T23:00Z", "a UTC back-off is kept")
        pk.write_json(path, {"a": {"recipe": "hello/1.0.0", "sources": {}, "built": "2026-11-26T08:13+10:00"}})
        with self.assertRaises(pk.Invalid) as cm:
            pk.load_state(path)
        self.assertIn("built is UTC", str(cm.exception))
