"""The cluster's shared files (pvebakery.cluster): the mutex every change to one is made under, the merge that keeps
another writer's changes, and run.json's entries. The mutex's directory is a plain one here: that only one mkdir
wins and that an old one expires are pmxcfs's, which no test here can show; `expire` plays it."""
import errno
import json
import os
import signal
import threading
import time
import unittest
from unittest import mock

import bakery
from bakery import LOCAL, pk


class Mutex(bakery.BuildBase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.clib, exist_ok=True)
        self.path = os.path.join(pk.LOCK_DIR, pk.MUTEX)
        self.file = os.path.join(self.clib, "x.json")

    def test_it_is_held_inside_and_gone_after(self):
        with pk.mutex():
            self.assertTrue(os.path.isdir(self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_a_second_waits_for_the_first(self):
        order, inside = [], threading.Event()
        self.patch("MUTEX_POLL", 0.01)

        def first():
            with pk.mutex():
                inside.set()
                time.sleep(0.2)
                order.append("first")
        t = threading.Thread(target=first)
        t.start()
        inside.wait(10)
        with pk.mutex():
            order.append("second")
        t.join()
        self.assertEqual(order, ["first", "second"])

    def test_one_left_by_a_killed_process_is_asked_to_expire_and_outwaited(self):
        os.makedirs(self.path)
        asked = []

        def expire(path, times):   # pmxcfs: removed once it's old enough, and the call fails either way
            asked.append((path, times))
            if len(asked) == 3:
                os.rmdir(path)
            raise PermissionError(errno.EACCES, "Permission denied", path)
        with mock.patch.object(pk.os, "utime", expire), mock.patch.object(pk.time, "sleep", lambda s: None), pk.mutex():
            pass
        self.assertEqual(asked, [(self.path, (0, 0))] * 3)
        self.assertGreater(pk.MUTEX_WAIT, 120, "pmxcfs's expiry")

    def test_one_that_stays_held_is_an_error(self):
        os.makedirs(self.path)
        with self.assertRaisesRegex(OSError, "stayed held"), pk.mutex(wait=-1):
            self.fail("not inside")
        self.assertTrue(os.path.isdir(self.path), "another's: left")

    def test_without_quorum_it_fails_at_once(self):
        real = os.mkdir

        def mkdir(path, *a):
            if path == self.path:
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return real(path, *a)
        with mock.patch.object(pk.os, "mkdir", mkdir), \
                mock.patch.object(pk.time, "sleep", lambda s: self.fail("waited")), \
                self.assertRaises(PermissionError), pk.mutex():
            self.fail("not inside")

    def test_a_stop_or_an_error_inside_frees_it(self):
        with self.assertRaises(pk.BuildFailed), pk.mutex():
            raise pk.BuildFailed("stopped", f"signal {signal.SIGTERM}", "x")
        self.assertFalse(os.path.exists(self.path))

    def stalled(self, seconds):
        """time.monotonic, <seconds> later from the second read on: a holder that stalled once it had the mutex. (The
        first two reads are the wait's limit and the time before the mkdir.)"""
        real, reads = time.monotonic, []

        def monotonic():
            reads.append(1)
            return real() + (seconds if len(reads) > 2 else 0)
        return mock.patch.object(pk.time, "monotonic", monotonic)

    def test_a_holder_that_stalled_writes_nothing_and_leaves_the_directory(self):
        """It may have expired meanwhile, and be another node's by now: neither file nor directory is touched."""
        pk.write_json(self.file, {"a": 1})
        with self.stalled(pk.MUTEX_LIMIT + 1), self.assertRaisesRegex(OSError, "held too long"):
            pk.update_json(self.file, {"a": 1}, {"a": 2})
        self.assertEqual(pk.load_json(self.file), {"a": 1})
        self.assertTrue(os.path.isdir(self.path), "left to expire")

    def test_one_that_was_only_slow_frees_it(self):
        with self.stalled(pk.MUTEX_LIMIT - 5):
            pk.update_json(self.file, {}, {"a": 2})
        self.assertEqual(pk.load_json(self.file), {"a": 2})
        self.assertFalse(os.path.exists(self.path))

    def test_a_slow_step_inside_must_fit_before_the_limit(self):
        with self.stalled(pk.MUTEX_LIMIT - 30 + 1), pk.mutex() as section:
            section.check()
            with self.assertRaises(OSError):
                section.check(30)

    # ---- merging

    def test_merge_applies_only_what_changed(self):
        for fresh, before, after, want in (
                ({"a": 1, "b": 9}, {"a": 1, "b": 2}, {"a": 3, "b": 2}, {"a": 3, "b": 9}),
                ({"a": 1, "new": 5}, {"a": 1}, {}, {"new": 5}),                               # removed
                ({}, {"a": 1}, {"a": 1}, {}),                                                 # removed by the other
                ({"x": {"k": 1, "o": 2}}, {"x": {"k": 1}}, {"x": {"k": 1, "n": 3}}, {"x": {"k": 1, "o": 2, "n": 3}}),
                ({"x": {"o": 2}}, {}, {"x": {"n": 3}}, {"x": {"o": 2, "n": 3}}),              # both made it
                ({"x": {"k": 1, "o": 2}}, {"x": {"k": 1}}, {"x": {}}, {"x": {"o": 2}}),
                ({"x": 1}, {"x": 1}, {"x": {"n": 3}}, {"x": {"n": 3}})):
            with self.subTest(fresh=fresh, before=before, after=after):
                was = json.dumps(fresh)
                self.assertEqual(pk.merge_changes(fresh, before, after), want)
                self.assertEqual(json.dumps(fresh), was, "not changed itself")

    def test_a_change_made_meanwhile_is_kept_and_a_broken_file_is_written_afresh(self):
        pk.write_json(self.file, {"alerted": {"other": "2026-10-16"}, "sources": {}})
        pk.update_json(self.file, {"sources": {}}, {"sources": {"s": "x"}, "alerted": {"mine": "2026-10-16"}})
        self.assertEqual(pk.load_json(self.file),
                         {"alerted": {"other": "2026-10-16", "mine": "2026-10-16"}, "sources": {"s": "x"}})
        for broken in ("{trunc", "[]"):
            with open(self.file, "w", encoding="utf-8") as f:
                f.write(broken)
            pk.update_json(self.file, {}, {"a": 1})
            self.assertEqual(pk.load_json(self.file), {"a": 1})

    # ---- run.json

    def run_json(self, doc):
        with open(pk.run_path(), "w", encoding="utf-8") as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))

    def entry(self, node=LOCAL, **kw):
        return {"node": node, "pid": 1, "proc": "b 1 1", "what": "refresh", "started": 5.0, **kw}

    def test_run_json_that_cant_be_understood_is_an_error_never_an_empty_one(self):
        for doc in ("{trunc", "[]", "3", {"jobs": 3}, {"jobs": [3]}, {"jobs": [{}]}, {"pid": 1, "started": 1.0},
                    {"jobs": [self.entry(proc="x")]}, {"jobs": [self.entry(proc=5)]},
                    {"jobs": [self.entry(started=None)]}):
            self.run_json(doc)
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                pk.run_entries()

    def test_an_older_releases_record_is_one_entry_without_a_process(self):
        self.run_json({"node": "node3", "pid": 4, "what": "build hello", "started": 5})
        (e,) = pk.run_entries()
        self.assertEqual((e["node"], e["what"], e["started"], e.get("proc")), ("node3", "build hello", 5.0, None))

    def test_the_header_an_older_release_reads(self):
        """One job, or several on a node: its node, pid, what and a fresh time. On two nodes: no node, which that
        release takes for a job it can't read, so it starts nothing."""
        pk.change_run(lambda entries: entries.append(self.entry()))
        doc = pk.load_json(pk.run_path())
        self.assertEqual((doc["node"], doc["pid"], doc["what"]), (LOCAL, 1, "refresh"))
        self.assertLess(abs(doc["started"] - time.time()), 60)
        pk.change_run(lambda entries: entries.append(self.entry("node3", proc="c 2 2")))
        self.assertNotIn("node", pk.load_json(pk.run_path()))
        self.assertEqual(self.v0_14_0(), "unknown (run.json unreadable)")
        pk.change_run(lambda entries: entries.pop())
        self.assertIsNone(self.v0_14_0(), "its own node's: run.lock is what stops it there")
        self.assertEqual(self.v0_14_0(here="node3"), LOCAL)
        pk.change_run(lambda entries: entries.clear())
        self.assertFalse(os.path.exists(pk.run_path()))

    def v0_14_0(self, here=LOCAL, online=(LOCAL, "node3")):
        """jobs.other_job as v0.14.0 has it."""
        try:
            with open(pk.run_path(), encoding="utf-8") as f:
                j = json.load(f)
            node, started = j["node"], float(j["started"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return "unknown (run.json unreadable)"
        if node == here or time.time() - started > 270 * 60:
            return None
        return node if node in online else None


if __name__ == "__main__":
    unittest.main()
