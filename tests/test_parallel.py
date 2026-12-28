"""Builds of different recipes at the same time (jobs.max_builds): who may start, what each keeps for itself (its
instances, staging, VMID, disk space, memory, parent), and what the clean-up of a cut-off build takes and leaves. On a
stub node (bakery.BuildBase); the other build is played from inside the first's test stage, in this process, as another
process's: os.getpid says so."""
import base64
import contextlib
import fcntl
import io
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import Helpers
from bakery import LOCAL, NOW, OTHER, VM_PARENT, pk

TAG = "pvebakery-build"
BOOT = "11111111-2222-3333-4444-555555555555"
GIB = 2**30


class Base(Helpers, bakery.BuildBase):
    def setUp(self):
        super().setUp()
        self.patch("MAX_BUILDS", 2)
        os.makedirs(self.clib, exist_ok=True)
        self.other = self.process()
        recipe = self.tree["recipes"]["hello"]
        self.tree["recipes"]["second"] = {v: dict(r, name="second") for v, r in recipe.items()}
        hello = self.tree["pipelines"]["hello"]
        self.tree["pipelines"]["second"] = {**hello, "name": "second",
                                            "recipe": hello["recipe"].replace("hello", "second")}
        self.log = mock.Mock()
        self.log.line = lambda text: self.said.append(text)
        self.said = []

    def process(self):
        """Another live process, for as long as the test runs."""
        p = subprocess.Popen(["sleep", "600"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def proc(self, p=None):
        return pk.queue_proc((p or self.other).pid)

    @contextlib.contextmanager
    def as_other(self):
        """This process passes for self.other."""
        with mock.patch.object(os, "getpid", lambda: self.other.pid):
            yield

    def dead(self):
        """The owner token of a build that was killed here."""
        p = subprocess.Popen(["sleep", "600"])
        token = pk.owner_token(LOCAL, pk.queue_proc(p.pid), time.time())
        p.kill()
        p.wait()
        return token

    def add(self, recipe="second", node=LOCAL, proc=None, **kw):
        """Another build's entry in run.json."""
        e = {"node": node, "pid": 7, "proc": proc or self.proc(), "what": f"build {recipe}", "recipe": recipe,
             "library": False, "started": time.time(), "owned": True, "slot": 2, **kw}
        pk.change_run(lambda entries: entries.append(e))
        return e

    def add_v0_15_0(self, recipe="second", node=LOCAL, proc=None):
        """A job's entry as v0.15.0's mark_job writes it: a build of <recipe>, or a refresh."""
        e = {"node": node, "pid": 7, "proc": proc or self.proc(), "what": f"build {recipe}" if recipe else "refresh",
             "recipe": recipe, "library": recipe is None, "started": time.time()}
        pk.change_run(lambda entries: entries.append(e))
        return e

    def v0_15_0_lock(self):
        """The locks a build of v0.15.0's takes, as the open files, or None: run.lock shared, build.lock alone."""
        files = contextlib.ExitStack()
        self.addCleanup(files.close)
        try:
            for name, how in (("run", fcntl.LOCK_SH), ("build", fcntl.LOCK_EX)):
                f = files.enter_context(open(os.path.join(pk.LIB, name + ".lock"), "w"))
                fcntl.flock(f, how | fcntl.LOCK_NB)
        except BlockingIOError:
            files.close()
            return None
        return files

    def drop(self, recipe="second"):
        def gone(entries):
            entries[:] = [e for e in entries if e.get("recipe") != recipe]
        pk.change_run(gone)

    def mine(self):
        return next(e for e in pk.run_entries() if pk.job_key(e) == pk.my_key())

    def meanwhile(self, what):
        """<what>() runs while the next build tests its image."""
        real, self.ran = pk.cve_scan, []

        def scan(*a):
            if not self.ran:
                self.ran.append(1)
                what()
            return real(*a)
        self.patch("cve_scan", scan)

    def staging(self):
        d = os.path.join(self.d, "staging")
        return os.listdir(d) if os.path.isdir(d) else []

    def vm(self, made_by=None, note=None):
        return {"name": "bake-x-1-build", "tags": TAG, "status": "running", "scsi0": "x",
                "description": note or (pk.owner_note(made_by) + "\n" if made_by else "")}


class SideBySide(Base):
    def test_two_builds_run_at_once_and_both_are_published_and_recorded(self):
        seen = {}

        def second():
            before = (dict(self.node()["vms"]), self.staging(), pk.run_entries())
            self.assertEqual([len(x) for x in before], [1, 1, 1], "the first build's instance, staging and entry")
            with self.as_other():
                seen["rc"], seen["out"] = self.run_it("second")
            self.assertEqual((dict(self.node()["vms"]), self.staging(), pk.run_entries()), before, "all untouched")
        self.meanwhile(second)
        rc, out = self.run_it()
        self.assertEqual((rc, seen.get("rc")), (0, 0), out + seen.get("out", ""))
        self.assertIn("left alone: its build still runs", seen["out"])
        for name in ("hello", "second"):
            self.assertEqual(self.state()[name]["build"], 1)
            self.assertTrue(os.path.exists(os.path.join(pk.IMPORT_DIR, f"img-{name}-1.0.0-1.qcow2")))
        self.assertEqual((self.node()["vms"], self.staging()), ({}, []))
        self.assertFalse(os.path.exists(pk.run_path()))

    def test_a_third_build_and_one_of_the_same_recipe_wait(self):
        said = []

        def others():
            with self.as_other(), mock.patch.object(pk, "LOCK_WAIT", 0):
                self.assertEqual(self.run_it("hello")[0], 1)
                said.append(self.posts[-1][1])
                with mock.patch.object(pk, "MAX_BUILDS", 1):
                    self.assertEqual(self.run_it("second")[0], 1)
                said.append(self.posts[-1][1])
        self.meanwhile(others)
        self.assertEqual(self.run_it()[0], 0)
        for text in said:
            self.assertIn("not started", text)
            self.assertIn("by build hello since", text, "the build it waits for")

    def test_a_build_that_fails_leaves_the_others_things(self):
        def second():
            before = (dict(self.node()["vms"]), self.staging(), pk.run_entries())
            self.node(fail=["systemctl"])
            with self.as_other():
                self.assertEqual(self.run_it("second")[0], 1)
            self.node(fail=[])
            self.assertEqual((dict(self.node()["vms"]), self.staging(), pk.run_entries()), before)
        self.meanwhile(second)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("failed", self.state()["second"])
        self.assertEqual(self.state()["hello"]["build"], 1)

    def test_who_may_run_beside_whom(self):
        def e(recipe, **kw):
            return {"proc": f"{BOOT} 1 1", "recipe": recipe, "library": False, "owned": True, **kw}
        a, b, publishing = e("a"), e("b"), e("a", library=True)
        for most, entries, recipe, clash in (
                (1, [a], "c", a), (2, [a], "c", None), (2, [a], "a", a), (2, [a, b], "c", b), (3, [a, b], "c", None),
                (3, [a, b], "b", b), (2, [publishing], "c", None), (8, [e("a", owned=False)], "c", True),
                (8, [e("a", proc=None)], "c", True), (8, [e(None, library=True)], "c", None)):
            with self.subTest(most=most, recipe=recipe, entries=entries), mock.patch.object(pk, "MAX_BUILDS", most):
                got = pk.conflict(entries, recipe, False)
                self.assertIs(got, entries[0] if clash is True else clash)

    def test_whose_turn_a_free_slot_is(self):
        for ahead, recipe, running, most, first in (
                ([], "a", [], 1, None), ([("x", "x")], "a", [], 1, "x"), ([("x", "x")], "a", ["x"], 1, "x"),
                ([("x", "x")], "a", [], 2, None), ([("x", "x")], "a", ["r"], 2, "x"),
                ([("x", "x"), ("y", "y")], "a", [], 2, "x"),
                ([("x", "r")], "a", ["r"], 2, None),                      # x waits for its recipe, not for a slot
                ([("x", "x"), ("x2", "x")], "a", [], 2, None),            # only one of them can take one
                ([("x", "a")], "a", [], 3, "x"),                          # the same recipe: the first to come
                ([("x", None)], "a", ["r"], 2, "x"),                      # an entry of v0.14.0's
                ([], "a", ["r", "s"], 2, None)):                          # none is free: the locks say so
            with self.subTest(ahead=ahead, running=running, most=most):
                self.assertEqual(pk.queue_turn(ahead, recipe, running, most), first)

    def test_the_slots_and_the_recipes_lock(self):
        locks = [pk.JobLock(r) for r in ("a", "a", "b", "c")]
        for lock in locks:
            self.addCleanup(lock.__exit__)
        self.assertEqual([lock.take() for lock in locks], [True, False, True, False])
        self.assertEqual((locks[0].slot, locks[2].slot), (1, 2))
        self.assertTrue(os.path.exists(os.path.join(pk.LIB, "build-2.lock")))
        self.assertFalse(self.v0_15_0_lock(), "beside slots 1 and 2")
        locks[0].free()
        self.assertTrue(locks[3].take())
        self.assertEqual(locks[3].slot, 1, "the lowest that's free")
        locks[3].free()
        self.assertFalse(self.v0_15_0_lock(), "slot 1 is free, but a build in slot 2 runs")
        locks[2].free()
        old = self.v0_15_0_lock()
        self.assertTrue(old)
        self.assertFalse(locks[0].take(), "a build of v0.15.0's runs")
        with pk.JobLock() as refresh:
            self.assertTrue(refresh.take(), "a refresh runs beside it")
        old.close()
        self.assertTrue(locks[0].take())

    def test_an_entry_that_lingers_stands_in_nobodys_way_but_a_running_one_does(self):
        self.add("second", slot=1)   # it let go of slot 1, which this build has now
        self.assertIsNone(pk.mark_job("build hello", "hello", 1))
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build hello"])
        pk.clear_job()
        self.add("second", slot=2)
        self.assertIsNone(pk.mark_job("build hello", "hello", 1))
        self.assertEqual(len(pk.run_entries()), 2)
        pk.clear_job()
        self.drop()
        self.add_v0_15_0("second")   # this build has build.lock, so that one has let go of it
        self.assertIsNone(pk.mark_job("build hello", "hello", 2))
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build hello"])

    def test_a_build_of_v0_15_0_on_another_node_runs_beside_none(self):
        self.on_other()
        self.add_v0_15_0("second", node=OTHER)
        with mock.patch.object(pk, "ask_node", lambda e: "live"):
            self.assertEqual(pk.mark_job("build hello", "hello", 1), OTHER)
            self.assertIsNone(pk.mark_job("refresh"), "a refresh does")
            pk.clear_job()
            self.drop()
            self.add_v0_15_0(None, node=OTHER)
            self.assertIsNone(pk.mark_job("build hello", "hello", 1), "beside its refresh, until it publishes")
            self.assertEqual(pk.mark_job("refresh"), OTHER)

    def test_v0_15_0_reads_what_this_release_writes(self):
        """Its conflict() refuses a build beside any entry with a recipe, and its lifecycle keeps every `parent`."""
        self.assertIsNone(pk.mark_job("build hello", "hello", 2))
        pk.name_parent("debian.qcow2")
        got = pk.load_json(pk.run_path())["jobs"][0]
        self.assertLessEqual({"node", "pid", "proc", "what", "recipe", "library", "started", "parent"}, set(got))
        self.assertEqual((got["recipe"], got["library"], got["parent"]), ("hello", False, "debian.qcow2"))

    def test_who_keeps_a_build_waiting_beside_v0_15_0(self):
        self.assertFalse(pk.queue_full("build", "hello"))
        self.add("second")
        self.assertFalse(pk.queue_full("build", "hello"), "a slot is left")
        self.drop()
        self.add_v0_15_0("second")
        self.assertTrue(pk.queue_full("build", "hello"))

    def test_every_running_build_is_named(self):
        self.assertIsNone(pk.mark_job("build hello", "hello", 1))
        self.assertRegex(pk.lock_holder("build"), "^an unmarked job$")
        self.add("second")
        self.add("third", proc=self.proc(self.process()))
        self.assertRegex(pk.lock_holder("build"), r"^build second since \S+, build third since \S+$")
        self.assertRegex(pk.lock_holder("build", recipe="third"), r"^build third since \S+$")
        with open(os.path.join(pk.LIB, "run.lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            self.assertRegex(pk.job_running(), r"^an image job runs here \(build second since .*, build third since ")
        jobs = {"build hello": f"running since 01:00 on {OTHER}", "refresh": "running since 02:00"}
        with mock.patch.object(pk, "other_job", lambda: OTHER), mock.patch.object(pk, "running", lambda: jobs):
            self.assertEqual(pk.job_running(), f"image jobs run: build hello running since 01:00 on {OTHER}, refresh "
                             "running since 02:00")

    # ---- the library

    def test_builds_publish_in_the_order_they_were_ready(self):
        me = pk.my_key()
        early, late = ({"node": LOCAL, "proc": self.proc(), "phase": "publish", "library": False, "started": 1,
                        "waits": w} for w in (10, 30))
        self.assertTrue(pk.before_me([early], set(), 20))
        self.assertFalse(pk.before_me([late], set(), 20))
        self.assertFalse(pk.before_me([early], {pk.job_key(early)}, 20), "over")
        self.assertFalse(pk.before_me([{**early, "node": me[0], "proc": me[1]}], set(), 20), "itself")

    def test_a_refresh_isnt_starved_by_builds_nor_a_build_by_it(self):
        wait = pk.LOCK_WAIT
        for waits, joined, build_first in ((100, 90, True), (90 + wait - 1, 90, True), (90 + wait, 90, False),
                                           (100, None, True)):
            with self.subTest(waits=waits, joined=joined):
                self.assertEqual(pk.goes_first(waits, joined), build_first)
        with mock.patch.object(pk, "MAX_BUILDS", 1):
            self.assertTrue(pk.goes_first(90 + wait, 90), "one build at a time: always")
        line = {"since": time.time() - wait - 60, "node": LOCAL, "proc": self.proc(), "windows": [], "restart": True}
        pk.write_json(pk.queue_path(), {"refresh": line})
        self.assertTrue(pk.before_me([], set(), time.time()), "it has let builds go first for long enough")
        pk.write_json(pk.queue_path(), {"refresh": {**line, "proc": None}})
        self.assertFalse(pk.before_me([], set(), time.time()), "it gave up: nothing comes")


class CleanUp(Base):
    def test_what_counts_as_a_leftover(self):
        mine, other = pk.owner_token(LOCAL, f"{BOOT} 1 1", 5), pk.owner_token(LOCAL, f"{BOOT} 2 2", 5)
        for got, state, strangers, left in ((other, "dead", True, True), (other, "live", False, False),
                                            (other, "unknown", False, False), (mine, None, False, False),
                                            (pk.UNREADABLE_OWNER, None, False, False),
                                            (None, None, False, True), (None, None, True, False)):
            with self.subTest(got=got, state=state, strangers=strangers):
                self.assertEqual(pk.why_kept(got, mine, state, strangers) is None, left)

    def test_an_owner_is_read_back_as_written(self):
        token = pk.owner_token("node-1", f"{BOOT} 12 345", 1700000000.5)
        self.assertEqual(token, f"node-1 {BOOT} 12 345 1700000000500")
        self.assertEqual(pk.owner_entry(token),
                         {"node": "node-1", "proc": f"{BOOT} 12 345", "started": 1700000000.5})
        self.assertEqual(pk.owner_in_note(f"a note\n{pk.owner_note(token)}\n"), token)
        self.assertEqual(pk.owner_of_dir(pk.owner_dir(token)), token)
        self.assertNotIn(" ", pk.owner_dir(token))
        for note in ("", None, "someone's own note"):
            self.assertIsNone(pk.owner_in_note(note))
        whole = pk.owner_note(token)
        for note in (pk.OWNER_LINE, f"{pk.OWNER_LINE} {token[:-14]}", f"{whole}\n{whole}", f"{whole} edited"):
            self.assertEqual(pk.owner_in_note(note), pk.UNREADABLE_OWNER, note)
        self.assertIsNone(pk.owner_of_dir("img-hello-1.0.0-9.qcow2.part"))
        self.assertEqual(pk.owner_of_dir("run_x"), pk.UNREADABLE_OWNER)

    def test_only_a_cut_off_builds_things_go(self):
        dead, live = self.dead(), pk.owner_token(LOCAL, self.proc(), time.time())
        away = pk.owner_token("node3", f"{BOOT} 7 7", 1.0)   # offline, and long ago: still not known to be over
        self.node(nodes={LOCAL: "online", "node3": "offline"}, vms={
            "9900": self.vm(dead), "9901": self.vm(live), "9902": self.vm(away), "9903": self.vm(),
            "9904": self.vm(note=pk.OWNER_LINE + " half"), "9950": {**self.vm(dead), "tags": "prod"},
            "9700": self.vm(dead)})
        kept = [pk.owner_dir(live), pk.owner_dir(away), "run_half"]
        for f in (*kept, pk.owner_dir(dead), "stray"):
            os.makedirs(os.path.join(self.d, "staging", f, "x"))
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(sorted(self.node()["vms"]), ["9700", "9901", "9902", "9904", "9950"],
                         "9903: no owner, and no job runs that writes none; 9700: outside this range")
        self.assertEqual(sorted(self.staging()), sorted(kept))
        self.assertIn(f"instance VM 9901 on {LOCAL} left alone: its build still runs", out)
        self.assertIn("node3 can't say whether its build still runs", out)
        said = [t for alert, t in self.posts if alert and "isn't cleaned up" in t]
        self.assertEqual(len(said), 2, "9902's and 9904's owners are in doubt")
        self.assertIn(f"build instance VM 9902 on {LOCAL} (owner: {away}) isn't cleaned up", said[0])
        self.assertEqual(len([t for _, t in self.posts if "not cleaned up: run_" in t]), 1, "staging's two, in one")
        self.posts.clear()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual([t for _, t in self.posts if "cleaned up" in t], [], "once a day")
        for v in ("9901", "9902", "9904", "9950"):
            self.assertNotRegex(self.calls(), rf"qm (stop|destroy|create) {v}\b")

    def test_a_dead_builds_things_go_while_a_running_ones_stay(self):
        def second():
            before = (dict(self.node()["vms"]), self.staging(), pk.run_entries())
            dead = self.dead()
            self.node(vms={**before[0], "9950": self.vm(dead)})
            os.makedirs(os.path.join(self.d, "staging", pk.owner_dir(dead)))
            self.add("third", proc=pk.owner_entry(dead)["proc"], vmids=[9901], space={LOCAL: 500}, slot=2)
            with self.as_other():
                rc, out = self.run_it("second")
            self.assertEqual(rc, 0, out)
            self.assertIn(f"leftover instance VM 9950 on {LOCAL}: destroying", out)
            self.assertIn("qm create 9901 ", self.calls(), "the dead one's VMID, room and slot are free")
            self.assertEqual((dict(self.node()["vms"]), self.staging(), pk.run_entries()), before)
        self.meanwhile(second)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)

    def test_leftovers_on_the_preferred_node_go_by_their_owner_too(self):
        """A runner's build there was cut off, or runs on after another node became the runner."""
        dead, live = self.dead(), pk.owner_token(LOCAL, self.proc(), time.time())
        self.on_other(vms={"9900": {**self.vm(dead), "node": OTHER}, "9901": {**self.vm(live), "node": OTHER}})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(list(self.node()["vms"]), ["9901"])
        self.assertIn(f"instance VM 9901 on {OTHER} left alone: its build still runs", out)

    def test_a_thing_with_no_owner_stays_while_an_older_pvebakery_may_run(self):
        self.assertIsNone(pk.mark_job("build hello", "hello"))
        mine = pk.owner_token(LOCAL, pk.my_key()[1], time.time())
        self.assertIsNone(pk.Leftovers(mine, NOW).kept(None))
        self.add(owned=False)   # beside this one, whatever its kind
        self.assertIn("an older pvebakery may still run", pk.Leftovers(mine, NOW).kept(None))
        self.drop()
        old = self.process()   # v0.15.0's: its process says whether it runs
        self.add_v0_15_0(proc=self.proc(old))
        self.assertIn("an older pvebakery may still run", pk.Leftovers(mine, NOW).kept(None))
        old.kill()
        old.wait()
        self.assertIsNone(pk.Leftovers(mine, NOW).kept(None), "it was cut off")
        self.drop()
        with mock.patch.object(pk, "run_entries", mock.Mock(side_effect=ValueError("unreadable"))):
            self.assertIsNotNone(pk.Leftovers(mine, NOW).kept(None), "can't tell")
        self.assertIsNone(pk.Leftovers(mine, NOW).kept(pk.owner_token(LOCAL, pk.my_key()[1], 5.0)),
                          "an earlier build of this very process")

    def test_the_owner_is_read_again_right_before_a_destroy(self):
        """Found as a leftover, then the VMID went to another build's new instance."""
        live = pk.owner_token(LOCAL, self.proc(), time.time())
        self.node(vms={"9900": self.vm(self.dead())})
        real = pk.claim_vmid

        def claim(vmid, *a):
            if vmid == 9900:
                self.node(vms={"9900": self.vm(live)})
            return real(vmid, *a)
        self.patch("claim_vmid", claim)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("another owner", out)
        self.assertEqual(list(self.node()["vms"]), ["9900"])
        self.assertNotRegex(self.calls(), r"qm (stop|destroy) 9900\b")

    def test_a_leftover_goes_before_the_room_it_holds_is_looked_at(self):
        """A killed build's VM has the memory, beside a running build: waiting for that one would be in vain."""
        self.node(vms={"9900": self.vm(self.dead())})
        self.add(memory={LOCAL: 1})
        self.patch("ROOM_WAIT", -1)
        self.patch("free_mib", lambda node: 1 if "9900" in self.node()["vms"] else 10**6)
        real, held = pk.take_room, []

        def take_room(*a):
            held.append(self.mine().get("vmids"))
            return real(*a)
        self.patch("take_room", take_room)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(held, [None], "the leftover's VMID isn't kept while it may wait")

    def test_a_clean_up_that_fails_is_a_failed_build_as_before(self):
        self.patch("take_room", lambda *a: self.fail("it goes no further"))
        e = subprocess.CalledProcessError(2, ["pvesh", "get", "/cluster/resources"], stderr="boom")
        with mock.patch.object(pk, "sweep_instances", mock.Mock(side_effect=e)):
            rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.state()["hello"]["failed"]["stage"], "setup pvesh get /cluster/resources")
        self.assertIn("Retries when an input changes", self.posts[-1][1])

    def test_a_leftover_with_another_name_is_said_once_a_day(self):
        """naming.instance_prefix was changed since, or it's a copy made by hand."""
        self.node(vms={"9900": {**self.vm(self.dead()), "name": "old-x-1-build"}})
        for want in (1, 0):
            self.posts.clear()
            rc, out = self.run_it()
            self.assertEqual(rc, 0, out)
            said = [t for alert, t in self.posts if alert and "never cleaned up" in t]
            self.assertEqual(len(said), want, self.posts)
        self.assertIn("VM 9900 is named old-x-1-build, not bake-", out)
        self.assertEqual(list(self.node()["vms"]), ["9900"])
        self.assertNotRegex(self.calls(), r"qm (stop|destroy) 9900\b")

    def test_a_leftover_whose_vmid_another_build_has_is_left_to_it(self):
        self.node(vms={"9900": self.vm(self.dead())})
        self.add(vmids=[9900])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("another build has its VMID", out)
        self.assertEqual(list(self.node()["vms"]), ["9900"])

    def test_a_destroy_needs_the_tag_and_the_owner(self):
        token = self.dead()
        for vm, made_by in ((self.vm(token), None), (self.vm(), token), (self.vm(token), self.dead()),
                            ({**self.vm(token), "tags": ""}, token), ({**self.vm(token), "name": "a-copy"}, token)):
            self.node(vms={"9900": vm}, cts={"9901": vm})
            for destroy, vmid in ((pk.destroy_vm, 9900), (pk.destroy_ct, 9901)):
                with self.assertRaises(pk.NotOurs):
                    destroy(LOCAL, vmid, self.log, made_by)
        self.assertNotRegex(self.calls(), "(qm|pct) (stop|destroy)")

    def test_containers_carry_their_owner_too(self):
        token = self.dead()
        infra = self.tree["infrastructure"]["default"]
        with mock.patch.object(pk.Container, "run_bootstrap"), mock.patch.object(pk.Container, "wait_ready"):
            ct = pk.Container(LOCAL, 9900, "bake-x-1-build", self.log, token)
            ct.create("pvebakery:vztmpl/x.tar.zst", infra, 4)
        self.assertEqual(pk.owner_in_note(ct.config()["description"]), token)
        self.assertIn(f"--description {pk.owner_note(token)}", self.calls())
        ct.destroy()
        self.assertEqual(self.node()["cts"], {})

    def test_a_guest_that_took_the_vmid_is_never_touched(self):
        """Made by hand between the choice of a VMID and the create."""
        real, taken = pk.Instance.create, []

        def create(inst, *a, **kw):
            if len(taken) < tries:
                taken.append(inst.vmid)
                self.node(others=[{"type": "qemu", "vmid": v, "node": LOCAL, "tags": TAG, "name": "by hand",
                                   "status": "running"} for v in taken])
            return real(inst, *a, **kw)
        for tries, want in ((pk.VMID_TRIES, 1), (1, 0)):   # this order: the last makes instances
            taken.clear()
            self.node(others=[])
            with self.subTest(tries=tries), mock.patch.object(pk.Instance, "create", create):
                rc, out = self.run_it()
                self.assertEqual(rc, want, out)
                self.assertEqual(len(set(taken)), tries, "another VMID each time")
                self.assertIn("has just been taken by another guest", out)
                for v in taken:
                    self.assertNotRegex(self.calls(), rf"qm (stop|destroy) {v}\b")

    def test_a_create_that_fails_for_its_own_reason_isnt_tried_again(self):
        made = []

        def create(inst, *a, **kw):
            made.append(inst.vmid)
            raise subprocess.CalledProcessError(255, ["qm", "create"], stderr="boom")
        with mock.patch.object(pk.Instance, "create", create):
            self.assertEqual(self.run_it()[0], 1)
        self.assertEqual(len(made), 1)

    def test_a_create_cut_off_from_here_may_run_on_so_no_second_instance_is_made(self):
        """The SSH connection dropped: Proxmox has written `lock: create` and its meta line, no tags."""
        def create(inst, *a, **kw):
            cfg = {"lock": "create", "meta": "rtime=1798338020301,uid=yztr3n2kuxpcyhocubac"}
            self.node(vms={str(inst.vmid): {"name": "", "tags": "", "status": "stopped", "cfg": cfg}})
            raise subprocess.CalledProcessError(255, ["qm", "create"], stderr="client_loop: send disconnect")
        with mock.patch.object(pk.Instance, "create", create):
            rc, out = self.run_it()
        self.assertEqual((rc, list(self.node()["vms"])), (1, ["9900"]), out)
        self.assertIn("couldn't destroy VM 9900: NotOurs", out)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"VM 9900 on {LOCAL} left alone: it's being created, or that was cut off", out)
        self.assertNotRegex(self.calls(), r"qm (stop|destroy) 9900\b")

    def test_a_range_full_of_what_was_left_alone_isnt_the_recipes_fault(self):
        self.tree["infrastructure"]["default"] = {**self.tree["infrastructure"]["default"], "vmidRange": [9900, 9901]}
        other = {"type": "qemu", "vmid": 9901, "node": LOCAL, "tags": "", "name": "x", "status": "stopped"}
        self.node(vms={"9900": self.vm(note=pk.OWNER_LINE + " half")}, others=[other])
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("no free VMID in 9900-9901", self.posts[-1][1])
        self.assertNotIn("failed", self.state().get("hello", {}))

    def test_a_staging_name_that_isnt_utf8_goes_too(self):
        ran = []

        def run_on(node, argv, timeout=300, input=None):
            ran.append(argv)
            return base64.b64encode(b"odd\xff\0plain\0").decode() if argv[0] == "bash" else ""
        mine = pk.owner_token(LOCAL, self.proc(), time.time())
        with mock.patch.object(pk, "run_on", run_on):
            pk.sweep_staging(OTHER, "/x/staging", pk.Leftovers(mine, NOW), self.log)
        self.assertEqual(ran[1], ["rm", "-rf", os.fsdecode(b"/x/staging/odd\xff"), "/x/staging/plain"])
        "".join(self.said).encode("utf-8")   # can be logged

    def test_a_snippet_is_written_under_a_name_of_the_builds_own(self):
        d = os.path.dirname(pk.SNIPPET_FILE)
        os.makedirs(d, exist_ok=True)
        old, new = (os.path.join(d, f"{os.path.basename(pk.SNIPPET_FILE)}.run_{x}.new") for x in ("old", "new"))
        for f, age in ((old, 7200), (new, 0)):
            open(f, "w").close()
            os.utime(f, (time.time() - age,) * 2)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(sorted(os.listdir(d)), sorted([os.path.basename(pk.SNIPPET_FILE), os.path.basename(new)]),
                         "a cut-off build's goes, another's that may be writing stays")

    def test_logs_another_build_prunes_too(self):
        d = os.path.join(pk.LOGS, "hello", "old")
        os.makedirs(d)
        with mock.patch.object(pk.os.path, "getmtime", mock.Mock(side_effect=FileNotFoundError(d))):
            pk.prune_logs(NOW)


class Room(Base):
    def setUp(self):
        super().setUp()
        self.assertIsNone(pk.mark_job("build hello", "hello", 1))
        self.addCleanup(pk.clear_job)

    def room(self, avail, memory=2048, gib=10):
        """take_room for <gib> GiB on this node with <avail> GiB free."""
        self.node(avail={LOCAL: avail * GIB})
        return pk.take_room(LOCAL, {LOCAL: gib}, memory, self.log)

    def test_a_build_alone_is_as_before_and_keeps_its_room(self):
        freed, waited = self.room(20)
        self.assertEqual(freed, {LOCAL: 0})
        self.assertLess(waited, 60)
        self.assertEqual({k: self.mine()[k] for k in ("on", "space", "memory")},
                         {"on": LOCAL, "space": {LOCAL: 10}, "memory": {LOCAL: 2048}})
        with self.assertRaisesRegex(pk.BuildFailed, "only 19.0 GiB free in pvebakery on .*; needs 20 for this build"):
            self.room(19)
        self.assertNotRegex(self.calls(), f"/nodes/{LOCAL}/status ", "memory isn't looked at")

    def test_beside_another_it_waits_until_theres_room(self):
        self.add(space={LOCAL: 15}, memory={LOCAL: 1})
        self.room(35)
        pk.release_room()
        waits = []

        def sleep(s):
            waits.append((s, "space" in self.mine()))
            if len(waits) == 2:
                self.drop()
        with mock.patch.object(pk.time, "sleep", sleep):
            self.room(34)
        self.assertEqual(waits, [(pk.ROOM_POLL, False)] * 2, "it holds nothing while it waits")
        self.assertIn("waiting for build second since", self.said[0])

    def test_a_build_that_comes_while_it_looks_has_memory_looked_at_at_once(self):
        """Two builds that begin together: the first look finds no other, the claim finds its entry."""
        self.add(memory={LOCAL: 1})
        real, looks = pk.others, []

        def others():
            looks.append(1)
            return ([], set()) if len(looks) == 1 else real()
        self.patch("others", others)
        real_sleep = time.sleep   # subprocess sleeps too, for milliseconds

        def sleep(s):
            self.assertNotEqual(s, pk.ROOM_POLL, "it waited")
            real_sleep(s)
        with mock.patch.object(pk.time, "sleep", sleep):
            self.room(20)
        self.assertEqual((len(looks), self.said), (2, []))
        self.assertEqual(self.mine()["memory"], {LOCAL: 2048})
        self.assertEqual(len(re.findall(f"/nodes/{LOCAL}/status ", self.calls())), 1)

    def test_memory_that_cant_be_read_is_unknown_and_waited_for(self):
        self.add(memory={LOCAL: 1})
        real, reads, waits = pk.others, [], []

        def others():
            reads.append(1)
            return ([], set()) if len(reads) == 1 else real()
        self.patch("others", others)
        self.patch("memory_free", lambda node: None)

        real_sleep = time.sleep

        def sleep(s):
            if s != pk.ROOM_POLL:
                return real_sleep(s)
            waits.append(s)
            self.drop()
        with mock.patch.object(pk.time, "sleep", sleep):
            self.room(20)
        self.assertEqual(waits, [pk.ROOM_POLL], "no busy loop")
        self.assertIn("unknown MiB of memory available", self.said[0])

    def unreadable(self, times):
        """pve.free_gib and cached_files fail the first <times>, each time another way."""
        errors = [subprocess.CalledProcessError(255, ["pvesh"]), subprocess.TimeoutExpired(["pvesh"], 120),
                  ValueError("not JSON")]
        def failing(real):
            left = [errors[i % 3] for i in range(times)]

            def read(*a):
                if left:
                    raise left.pop()
                return real(*a)
            return read
        for name in ("free_gib", "cached_files"):
            self.patch(name, failing(getattr(pk, name)))

    def test_free_space_that_cant_be_read_doesnt_end_a_wait(self):
        self.add(space={LOCAL: 1})
        self.unreadable(3)
        real_sleep, waits = time.sleep, []

        def sleep(s):
            if s != pk.ROOM_POLL:
                return real_sleep(s)
            waits.append(s)
            self.drop()   # nor does it once that build has ended
        with mock.patch.object(pk.time, "sleep", sleep):
            self.room(20)
        self.assertEqual(len(waits), 3)
        self.assertIn("can't be read", self.said[0])
        pk.release_room()
        self.add(space={LOCAL: 1})
        self.unreadable(9)
        self.patch("ROOM_WAIT", -1)
        with self.assertRaisesRegex(pk.NoRoom, "the free space in .* can't be read"):
            self.room(20)

    def test_storage_that_cant_be_read_fails_a_build_with_nothing_to_wait_for(self):
        pk.clear_job()
        for name in ("free_gib", "cached_files"):
            with self.subTest(name=name), mock.patch.object(pk, name, mock.Mock(side_effect=ValueError("not JSON"))):
                rc, out = self.run_it()
                self.assertEqual(rc, 1, out)
                self.assertIn("failed at setup (storage)", self.posts[-1][1])
                self.assertIn("Retries at the next run", self.posts[-1][1])
                self.assertEqual(self.state().get("hello", {}), {})

    def test_run_json_is_read_again_for_a_while_but_a_copy_doesnt_wait_for_it(self):
        self.add(space={LOCAL: 6})
        real, fails, waits = pk.run_entries, [], []

        def run_entries(again=False):
            if fails:
                raise fails.pop()
            return real(again)
        self.patch("run_entries", run_entries)
        with mock.patch.object(pk.time, "sleep", waits.append), redirect_stdout(io.StringIO()):
            fails[:] = [OSError(5, "I/O error"), ValueError("unreadable")]
            self.assertEqual(len(pk.others()[0]), 1)
            self.assertEqual(waits, [pk.LOCK_POLL] * 2)
            fails[:] = [OSError(5, "I/O error")]
            self.assertEqual(pk.reserved_gib(LOCAL), 0)
            self.assertEqual(len(waits), 2)

    def test_the_recycle_bin_stays_when_emptying_it_isnt_enough(self):
        self.add(space={LOCAL: 15})
        self.patch("ROOM_WAIT", -1)
        emptied = []
        with mock.patch.object(pk, "make_room", lambda n, gib, log, pinned: emptied.append(gib) or gib):
            with mock.patch.object(pk, "size_gib", lambda pinned: 4), self.assertRaises(pk.NoRoom):
                self.room(30)
            self.assertEqual(emptied, [])
            with mock.patch.object(pk, "size_gib", lambda pinned: 5):
                self.room(30)
            self.assertEqual(emptied, [35])

    def test_a_pinned_image_in_the_bin_counts_as_no_room(self):
        os.makedirs(pk.BIN, exist_ok=True)
        with open(os.path.join(pk.BIN, "img-hello-1.0.0-1.qcow2"), "wb") as f:
            f.write(os.urandom(2**20))
        self.assertGreater(pk.size_gib(), 0)
        self.assertEqual(pk.size_gib({"img-hello-1.0.0-1.qcow2"}), 0)

    def test_a_few_seconds_without_quorum_dont_end_a_build(self):
        real, fails = pk.change_mine, [1, 1]

        def change_mine(change):
            if fails:
                fails.pop()
                raise OSError(30, "Read-only file system")
            return real(change)
        self.patch("LOCK_POLL", 0)
        with mock.patch.object(pk, "change_mine", change_mine), redirect_stdout(io.StringIO()):
            self.assertEqual(pk.reserve_vmid({"vmidRange": [9900, 9999]}), 9900)
        self.assertEqual(fails, [])

    def test_memory_counts_beside_another_build(self):
        self.add(space={LOCAL: 1}, memory={LOCAL: 4096})
        self.patch("ROOM_WAIT", -1)
        self.node(memory={LOCAL: 6144})
        self.room(100)
        for mib in (6143, None):
            with self.subTest(mib=mib), mock.patch.object(pk, "free_mib", mock.Mock(
                    return_value=mib, side_effect=None if mib else OSError("no answer"))):
                with self.assertRaisesRegex(pk.NoRoom, "of memory available"):
                    self.room(100)

    def test_a_node_that_is_full_whoever_runs_waits_while_another_does(self):
        self.add(space={LOCAL: 15})
        self.patch("ROOM_WAIT", -1)
        with self.assertRaisesRegex(pk.NoRoom, "no room beside build second since"):
            self.room(5)

    def test_another_nodes_room_doesnt_count_here(self):
        self.add(space={OTHER: 500}, memory={OTHER: 10**6})
        self.room(20)

    def test_a_copy_leaves_the_room_builds_keep(self):
        m = {"file": "img-hello-1.0.0-1.qcow2", "size": 5 * GIB}
        self.node(avail={LOCAL: 20 * GIB})
        pk.need_room(LOCAL, m)
        self.add(space={LOCAL: 6})
        with self.assertRaisesRegex(RuntimeError, "6 of it kept for running builds; img-hello"):
            pk.need_room(LOCAL, m)
        self.add("dead", proc=pk.owner_entry(self.dead())["proc"], space={LOCAL: 500})
        self.node(avail={LOCAL: 21 * GIB})
        pk.need_room(LOCAL, m)

    def test_two_builds_never_get_the_same_vmid(self):
        infra = {"vmidRange": [9900, 9902]}
        self.assertEqual(pk.reserve_vmid(infra), 9900)
        self.assertEqual(self.mine()["vmids"], [9900])
        with self.as_other():
            self.assertIsNone(pk.mark_job("build second", "second", 2))
            self.assertEqual(pk.reserve_vmid(infra), 9901)
            self.assertFalse(pk.claim_vmid(9900))
        self.node(others=[{"type": "qemu", "vmid": 9900, "node": LOCAL, "tags": "", "name": "x", "status": "stopped"}])
        self.assertEqual(pk.reserve_vmid(infra), 9902)
        with self.as_other():
            self.node(others=[{"type": "qemu", "vmid": v, "node": LOCAL, "tags": "", "name": "x", "status": "stopped"}
                              for v in (9900, 9901)])
            with self.assertRaisesRegex(pk.NoRoom, "no free VMID in 9900-9902 beside build hello"):
                pk.reserve_vmid(infra)
            pk.clear_job()
        self.node(others=[{"type": "qemu", "vmid": v, "node": LOCAL, "tags": "", "name": "x", "status": "stopped"}
                          for v in (9900, 9901, 9902)])
        with self.assertRaises(pk.BuildFailed) as cm:
            pk.reserve_vmid(infra)
        self.assertTrue(cm.exception.record, "full of others' guests: as before")

    def test_a_vmid_reserved_since_it_was_looked_up_isnt_taken(self):
        real, looked = pk.free_vmid, []

        def free_vmid(infra, taken=()):
            v = real(infra, taken)
            if not looked:
                self.add(vmids=[v])
            looked.append(v)
            return v
        self.patch("free_vmid", free_vmid)
        self.assertEqual(pk.reserve_vmid({"vmidRange": [9900, 9999]}), 9901)
        self.assertEqual(looked, [9900, 9901])

    def test_what_cant_be_written_down_isnt_recorded_as_a_failure(self):
        self.patch("RIDE_OUT", -1)
        with mock.patch.object(pk, "change_mine", mock.Mock(side_effect=OSError(30, "Read-only file system"))):
            for step in (lambda: self.room(100), lambda: pk.reserve_vmid({"vmidRange": [9900, 9999]}),
                         pk.parent_checked):
                with self.assertRaises(pk.BuildFailed) as cm:
                    step()
                self.assertFalse(cm.exception.record)

    # ---- the parent

    def test_a_build_waits_for_anothers_download_of_the_same_parent(self):
        file = "debian-13-genericcloud-amd64-20261201-2700.qcow2"
        self.room(100)
        self.add("second", on=LOCAL, parent=file)
        self.add("third", on=OTHER, parent=file, proc=self.proc(self.process()))
        before = pk.name_parent(file)
        self.assertEqual(before, {(LOCAL, self.proc(), None)}, "on the same node")
        waits = []

        def sleep(_):
            waits.append(1)
            with open(os.path.join(pk.IMPORT_DIR, file), "w", encoding="utf-8") as f:
                f.write("x")
        with mock.patch.object(pk.time, "sleep", sleep):
            pk.wait_parent(file, before, LOCAL, "import", self.log)
            self.assertEqual(len(waits), 1, "until it's there")
            os.remove(os.path.join(pk.IMPORT_DIR, file))
            self.drop()
            pk.wait_parent(file, before, LOCAL, "import", self.log)
        self.assertEqual(len(waits), 1, "or until that build ended")

    def test_a_list_that_cant_be_read_doesnt_end_the_wait_for_a_parent(self):
        self.room(100)
        self.add(on=LOCAL, parent="x.qcow2")
        before = pk.name_parent("x.qcow2")
        self.drop()   # it has ended: only a list that was read says whether the file is there
        self.unreadable(3)
        waits = []
        with mock.patch.object(pk.time, "sleep", waits.append):
            pk.wait_parent("x.qcow2", before, LOCAL, "import", self.log)
        self.assertEqual(waits, [pk.LOCK_POLL] * 3)
        self.patch("DOWNLOAD_TIMEOUT", 0.05)
        self.patch("LOCK_POLL", 0.01)
        with mock.patch.object(pk, "cached_files", mock.Mock(side_effect=ValueError("not JSON"))), \
                self.assertRaisesRegex(pk.NoRoom, "couldn't be read") as cm:
            pk.wait_parent("x.qcow2", before, LOCAL, "import", self.log)
        self.assertEqual(cm.exception.beside, before)

    def test_a_wrong_parent_stays_while_another_build_uses_it(self):
        self.room(100)
        gone = []
        self.add(on=LOCAL, parent=VM_PARENT["file"], checked=True)
        self.assertFalse(pk.drop_bad_parent(VM_PARENT["file"], LOCAL, gone.append))
        self.assertTrue(pk.drop_bad_parent(VM_PARENT["file"], OTHER, gone.append), "another node's file")
        self.drop()
        self.add(on=LOCAL, parent=VM_PARENT["file"])
        self.assertTrue(pk.drop_bad_parent(VM_PARENT["file"], LOCAL, gone.append), "not checked yet: wrong for it too")
        self.assertEqual(gone, [pk.PARENT_RM] * 2)


class NoRoomRun(Base):
    UNIT = "pvebakery@hello.service"

    def setUp(self):
        super().setUp()
        self.patch("TREE", os.path.abspath(pk.CFG["tree"]))   # as its unit runs it
        self.assertTrue(pk.repeatable())

    def started(self):
        return self.node().get("started", [])

    def finish(self, recipe, beside=None):
        """Another build here ends."""
        lock = pk.JobLock(recipe)
        lock.frees, lock.since, lock.beside = {"build", "library"}, time.time(), beside
        out = io.StringIO()
        before = signal.getsignal(signal.SIGTERM)
        try:
            with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
                pk.finish_job(lock, f"build {recipe}")
        finally:
            signal.signal(signal.SIGTERM, before)
            lock.__exit__()

    def test_it_waits_in_line_for_a_build_to_end(self):
        second = self.add(space={LOCAL: 95})
        self.patch("ROOM_WAIT", -1)
        rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        line = pk.queue_read()["build hello"]
        self.assertEqual((line["proc"], line["room"], line["recipe"]), (None, True, "hello"))
        self.assertEqual(self.started(), [], "not itself: nothing has freed any room")
        self.finish("third", {pk.job_key(second)})
        self.assertEqual(self.started(), [], "nor by one that found none either")
        self.assertIn("build third", pk.queue_read())
        self.drop()
        self.finish("second")
        self.assertEqual(self.started(), [self.UNIT, "pvebakery@third.service"], "in the order they came")

    def test_a_build_that_ended_before_it_was_in_line_isnt_missed(self):
        self.add(space={LOCAL: 95})
        self.patch("ROOM_WAIT", -1)
        real = pk.queue_room

        def queue_room(*a):
            real(*a)
            self.drop()
        self.patch("queue_room", queue_room)
        self.assertEqual(self.run_it()[0], 1)
        self.assertEqual(self.started(), [self.UNIT], "once")

    def test_the_preferred_node_full_of_another_builds_room_builds_here(self):
        for kept in ({"space": {OTHER: 95}}, {"memory": {OTHER: 65536}}):
            with self.subTest(kept=kept):
                self.on_other()
                self.add(**kept)
                rc, out = self.run_it()
                self.assertEqual(rc, 0, out)
                self.assertIn("kept for other builds, needs", out)
                self.assertNotRegex(self.calls(), rf"root@{OTHER} .*qm create")
                self.drop()

    def test_memory_and_vmid_go_once_the_test_instance_has(self):
        real, seen = pk.take_library, []

        def take_library(*a):
            seen.append(self.mine())
            return real(*a)
        self.patch("take_library", take_library)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("memory", seen[0])
        self.assertNotIn("vmids", seen[0])
        self.assertIn(LOCAL, seen[0]["space"])

    # ---- the library, with several builds

    def ready_before(self):
        """Another build here has been ready to publish for longer."""
        self.add(phase="publish", waits=time.time() - 100)

    def test_a_build_lets_one_that_was_ready_before_it_publish_first(self):
        poll, real, waits = 0.0123, time.sleep, []   # poll: unlike any other wait's
        self.patch("LOCK_POLL", poll)
        self.meanwhile(self.ready_before)

        def sleep(s):
            if s != poll:
                return real(s)
            waits.append(os.listdir(pk.IMPORT_DIR))
            self.assertLess(len(waits), 50, "waits for ever")
            return self.drop() if len(waits) == 2 else None
        with mock.patch.object(pk.time, "sleep", sleep):
            rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(waits, [[VM_PARENT["file"]]] * 2, "nothing published until that one has gone")

    def test_when_its_time_is_up_a_build_publishes_whoevers_turn_it_is(self):
        self.patch("LOCK_POLL", 0.01)
        self.patch("LOCK_WAIT", 0)
        self.patch("JOB_MAX", 0)
        self.meanwhile(self.ready_before)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state()["hello"]["build"], 1)

    def test_no_room_beside_another_is_a_notice_and_nothing_is_recorded(self):
        self.add(space={LOCAL: 95})
        self.patch("ROOM_WAIT", -1)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", out):
            rc = pk.run_pipeline(self.tree, "hello", NOW, "abc1234def")
        self.assertEqual(rc, 1, out.getvalue())
        alert, text = self.posts[-1]
        self.assertFalse(alert)
        self.assertIn("not built on", text)
        self.assertIn("no room beside build second since", text)
        self.assertIn("starts when another build ends or at the next daily run", text)
        self.assertNotIn("hello", pk.load_state(pk.STATE) if os.path.exists(pk.STATE) else {}, "nor backed off")
        self.assertNotIn("qm create", self.calls())
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build second"])

    def test_a_stop_while_it_waits_for_room_isnt_recorded(self):
        self.add(space={LOCAL: 95})
        real = time.sleep

        def sleep(s):
            if s != pk.ROOM_POLL:
                return real(s)
            return signal.raise_signal(signal.SIGTERM)
        with mock.patch.object(pk.time, "sleep", sleep):
            rc, out = self.run_it()
        self.assertEqual(rc, 1, out)
        self.assertIn("failed at stopped", self.posts[-1][1])
        self.assertIn("Retries at the next run", self.posts[-1][1])
        self.assertNotIn("failed", self.state().get("hello", {}) if os.path.exists(pk.STATE) else {})
        self.assertEqual([e["what"] for e in pk.run_entries()], ["build second"])


if __name__ == "__main__":
    unittest.main()
