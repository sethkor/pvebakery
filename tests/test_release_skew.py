"""Release skew (issue 65, part 2) on a stub node: the runner's daily run reads every other node's pvebakery release
over the (stub) root SSH and records it in daily.json; the weekly summary names each node not on the runner's
release, with the fix. node1 is the runner, on 1.2.3; the stub's other nodes answer with st["releases"], are
unreachable over SSH (st["unreachable"]) or offline. Skew never fails the daily run, alerts or holds a build."""
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import NOW, pk

WHEN = "2026-10-16T02:00Z"   # NOW, as the record and the summary show it


class Skew(bakery.BuildBase):
    def setUp(self):
        super().setUp()
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        with open(os.path.join(t.name, "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.2.3\n")
        self.rel = t.name
        self.patch("RELEASE", t.name)   # the runner's own release: the copy that's running

    def cluster(self, releases, offline=(), unreachable=()):
        nodes = {"node1": "online", **{n: "online" for n in releases}, **{n: "offline" for n in offline},
                 **{n: "online" for n in unreachable}}
        self.node(nodes=nodes, releases=releases, unreachable=list(unreachable))

    def daily(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            started = pk.daily(self.tree, NOW)
        return started, err.getvalue()

    def record(self):
        with open(os.path.join(self.clib, "daily.json"), encoding="utf-8") as f:
            return json.load(f)["releases"]

    def skew(self):
        """The summary's release lines."""
        return [x for x in pk.summary(self.tree, NOW).splitlines() if x.startswith("• pvebakery ")]

    def test_every_node_on_the_runners_release(self):
        self.cluster({"node2": "1.2.3", "node3": "1.2.3"})
        started, err = self.daily()
        self.assertEqual(started, ["hello"])
        self.assertEqual(self.record(), {"at": WHEN, "release": "1.2.3", "nodes": {"node2": "1.2.3", "node3": "1.2.3"}})
        self.assertEqual(self.skew(), [f"• pvebakery 1.2.3 on every node (checked {WHEN})"])
        self.assertIn(f"pvebakery 1.2.3 on every node (checked {WHEN})", err, "the journal has it too")
        self.assertIn("root@node2 cat ", self.calls(), "read over the root SSH")

    def test_one_node_behind(self):
        self.cluster({"node2": "1.2.3", "node3": "1.2.2"})
        started, err = self.daily()
        self.assertEqual(started, ["hello"], "skew holds no build")
        self.assertEqual(self.record()["nodes"], {"node2": "1.2.3", "node3": "1.2.2"})
        line = (f"• pvebakery release skew: node3 on 1.2.2, not the runner's 1.2.3 (checked {WHEN}): "
                "pvebakery install-nodes node3")
        self.assertEqual(self.skew(), [line], "node2, on the runner's release, isn't named")
        self.assertIn(line[2:], err)
        self.assertFalse([t for a, t in self.posts if a], "no alert: the summary reports it")

    def test_a_node_unreachable_or_offline(self):
        self.cluster({}, offline=["node3"], unreachable=["node2"])
        self.assertEqual(self.daily()[0], ["hello"])
        self.assertEqual(self.record()["nodes"], {"node2": "unreachable", "node3": "offline"})
        self.assertEqual(self.skew(), [
            f"• pvebakery release skew: node2 unreachable (online, but no answer over the cluster's root SSH), not "
            f"the runner's 1.2.3 (checked {WHEN}): once it answers, pvebakery install-nodes node2",
            f"• pvebakery release skew: node3 unreachable (offline), not the runner's 1.2.3 (checked {WHEN}): once "
            f"it's back, pvebakery install-nodes node3"])
        self.assertNotIn("root@node3", self.calls(), "an offline node isn't tried")

    def test_an_answer_that_isnt_a_release(self):
        self.cluster({"node2": "garbage\x1b[31m and more text than fits in a line\nsecond"})
        self.assertEqual(self.daily()[0], ["hello"])
        rec = self.record()
        self.assertEqual(rec["nodes"], {"node2": "unreadable"})
        self.assertEqual(rec["answers"], {"node2": "garbage?[31m and more text than fits in …"},
                         "shortened, printable")
        self.assertEqual(self.skew(), [
            "• pvebakery release skew: node2 release unreadable ('garbage?[31m and more text than fits in …'), "
            f"not the runner's 1.2.3 (checked {WHEN}): check its {pk.INSTALL_LIB}/current, then pvebakery "
            "install-nodes node2"])

    def test_not_installed_and_newer(self):
        self.cluster({"node2": "none", "node3": "1.3.0"})
        self.daily()
        self.assertEqual(self.skew(), [
            f"• pvebakery release skew: node2 not installed, not the runner's 1.2.3 (checked {WHEN}): "
            "pvebakery install-nodes node2",
            f"• pvebakery release skew: node3 on 1.3.0, newer than the runner's 1.2.3 (checked {WHEN}): "
            f"pvebakery install-nodes node1, run on node3; or, if a rollback missed it, {pk.INSTALL_LIB}/1.3.0/"
            "install.sh --rollback 1.2.3 --this-node, run on node3"])

    def test_nodes_that_cant_be_listed(self):
        self.cluster({"node2": "1.2.2"})

        def fails():
            raise ValueError("bad json")
        self.patch("online_nodes", fails)
        self.assertEqual(self.daily()[0], ["hello"], "the daily run goes on")
        self.assertEqual(self.skew(), [f"• pvebakery releases: not checked at {WHEN}: can't list the cluster's nodes "
                                       "(pvesh get /nodes): ValueError"])

    def test_a_probe_that_cant_start_is_unreachable(self):
        self.cluster({"node2": "1.2.3"})

        def no_ssh(node):
            raise FileNotFoundError("ssh")
        self.patch("probe", no_ssh)
        self.assertEqual(self.daily()[0], ["hello"])
        self.assertEqual(self.record()["nodes"], {"node2": "unreachable"})

    def test_a_check_that_raises_still_lets_the_builds_start(self):
        def boom(now):
            raise RuntimeError("unexpected")
        with mock.patch.object(pk.module("releases"), "check", boom):
            self.assertEqual(self.daily()[0], ["hello"])
        self.assertEqual(self.skew(), [f"• pvebakery releases: not checked at {WHEN}: RuntimeError"])

    def test_a_warning_recorded_while_it_checks_is_kept(self):
        """The release probes run before daily.json is read: a warning a running build records meanwhile (its
        testSecrets sources') isn't overwritten by this run's write."""
        self.cluster({"node2": "1.2.3"})
        check = pk.module("releases").check

        def slow(now):
            common, path = pk.module("common"), os.path.join(self.clib, "daily.json")
            rec = common.load_json(path)
            rec.setdefault("alerted", {})["secret:build"] = "2026-01-01"
            common.write_json(path, rec)
            return check(now)
        with mock.patch.object(pk.module("releases"), "check", slow):
            self.assertEqual(self.daily()[0], ["hello"])
        with open(os.path.join(self.clib, "daily.json"), encoding="utf-8") as f:
            rec = json.load(f)
        self.assertEqual(rec["alerted"].get("secret:build"), "2026-01-01")
        self.assertEqual(rec["releases"]["nodes"], {"node2": "1.2.3"})

    def test_daily_json_unreadable(self):
        os.makedirs(self.clib, exist_ok=True)
        with open(os.path.join(self.clib, "daily.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(self.skew(), ["• pvebakery releases: daily.json unreadable (JSONDecodeError)"])

    def test_the_runners_own_release_unreadable(self):
        self.cluster({"node2": "1.2.3"})
        self.daily()
        with open(os.path.join(self.rel, "VERSION"), "w", encoding="utf-8") as f:
            f.write("")
        self.assertEqual(self.skew(), ["• pvebakery releases: this runner's own release can't be read ('unknown'): "
                                       f"check its {pk.INSTALL_LIB}/current/VERSION"])

    def test_summary_before_any_daily_run(self):
        self.assertEqual(self.skew(),
                         ["• pvebakery releases: not checked yet (the daily run on the runner checks them)"])

    def test_a_record_from_another_release(self):
        self.cluster({"node2": "1.2.2"})
        self.daily()
        with open(os.path.join(self.rel, "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.2.4\n")   # this runner upgraded since
        self.assertEqual(self.skew(), [f"• pvebakery releases: last checked at {WHEN} against 1.2.3, not this "
                                       "runner's 1.2.4: the next daily run checks again"])
