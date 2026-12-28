"""A two-slots template's data volume on the stub cluster: a blank one at the first launch, handed from the old slot to
the new one at each refresh, put back when the new slot fails with it or the move fails (or the old slot fails its
check too, or systemd stops the run, as that put-back begins or as a handover is given up included), never started on
either slot when it can't be found, an old slot that won't start (the alert says where its volume may be), a handover
cut off and put back by the next run (the old slot's launch command run again exactly when the marker says it hasn't
run), one that finished but wasn't recorded kept, the old slot asked again whether it's idle, an old slot already
stopped never said to run, a volume on both slots refused, a slot holding any other volume never destroyed, and the
volume's slot moved by HA to another node (the new slot made beside it; the image missing there costs no rollback
slot). Run: tests/run.sh tests/test_two_slots_data.py

hello's slots are VMs 9001/9002 on node2 (RefreshBase); this node is node1."""
import io
import signal
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import OTHER, pk

MOUNT = "mountpoint -q /srv/data"
LAUNCH = "touch /run/hello-launched"
IMG1, IMG2, IMG3 = (f"img-hello-1.0.0-{n}.qcow2" for n in (1, 2, 3))


class TwoSlotsData(bakery.RefreshBase):

    def setUp(self):
        super().setUp()
        self.tree["launch-templates"]["hello"].update(
            ha=True, replicate=True, dataVolume={"sizeGiB": 1, "mountPoint": "/srv/data"},
            healthCheck={"baked": "systemctl is-active -q hello.service", "command": MOUNT})
        self.enable("hello")

    def data(self, v):
        return (self.vm(v) or {}).get("cfg", {}).get("scsi1")

    def alerts(self):
        return [t for a, t in self.posts if a]

    def resume(self, fails=1):
        """refresh_all with the template disabled (a marker is settled whatever `enabled` says): its output."""
        self.tree["launch-templates"]["hello"]["enabled"] = False
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), fails, out.getvalue())
        return out.getvalue()

    def launched(self, v, since=0):
        """The launch command's runs in VM <v> from script <since> on."""
        return [sc for n, sc in self.node()["scripts"][since:] if n == f"hello-{v}" and LAUNCH in sc]

    def test_a_first_launch_gets_a_blank_volume_and_each_refresh_hands_it_over(self):
        self.assertEqual(self.run_it()[0], 0)
        self.assertTrue(self.data(9001), "a new, blank volume")
        self.assertEqual(self.node().get("moves", []), [])
        self.assertEqual(self.run_it()[0], 0)   # image 2 into 9002, the volume follows
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2))
        self.assertIn("local-zfs:vm-9002-", self.data(9002), "renamed to the new slot's")
        self.assertIsNone(self.data(9001), "never on two slots")
        self.assertEqual(self.vm(9001)["status"], "stopped", "kept for rollback, with its root disk")
        self.assertEqual(self.node()["moves"], ["9001 scsi1 -> 9002 scsi1"])
        self.assertIn("data volume handed over from VM 9001", self.posts[-1][1])
        self.assertEqual(self.node()["ha"], {"vm:9002": "started"})
        self.assertNotIn("handover", self.guests()["hello"], "the marker cleared")
        c = self.calls()
        moved = c.index("qemu/9001/move_disk")
        self.assertLess(c.index("qemu/9001/status/shutdown"), moved, "the old slot down first")
        self.assertLess(c.rindex("qemu/9002/status/shutdown", 0, moved), moved, "and the new one")
        self.assertLess(moved, c.index("create /cluster/ha/resources --sid vm:9002"), "in HA only once it has it")
        self.assertEqual(self.run_it()[0], 0)   # image 3: back into 9001, whose old root is destroyed first
        self.assertEqual((self.vm(9001)["image"], self.vm(9001)["status"]), (IMG3, "running"))
        self.assertTrue(self.data(9001))
        self.assertIsNone(self.data(9002))
        self.assertEqual(self.node()["moves"], ["9001 scsi1 -> 9002 scsi1", "9002 scsi1 -> 9001 scsi1"])

    def test_replicas_that_stay_on_a_stopped_slot_dont_say_it_runs(self):
        self.run_it()
        self.node(repl_lazy=True, repl_stuck=True)   # a replication target offline
        self.patch("REPLICA_DROP_POLL", 0)
        self.patch("REPLICA_DROP_WAIT", 0)
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        self.run_it()
        self.assertIn("nothing stopped, VM 9001 is stopped, as before this refresh, VM 9002 stopped", self.alerts()[-1])
        self.assertNotIn("still runs", self.alerts()[-1])
        self.assertNotIn("hello", self.holds())
        self.assertTrue(self.data(9001))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("stopped", "stopped"))

    def test_a_stopped_slot_with_the_volume_is_never_said_to_run(self):
        self.run_it()
        self.node(fail=["9002|systemctl is-active -q hello.service"])   # image 2's baked check fails
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        self.run_it()
        self.assertIn("VM 9001, the active slot, was already stopped and is left as it was", self.alerts()[-1])
        self.assertNotIn("still runs", self.alerts()[-1])
        self.assertTrue(self.data(9001), "the volume where it was")
        self.assertIsNone(self.vm(9002))
        self.node(fail=[])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 0)
        self.assertTrue(self.data(9002))
        self.assertIn(f"VM 9001 ({IMG1}) was already stopped, kept for rollback; data volume handed over from VM 9001",
                      self.posts[-1][1])

    def test_the_new_slot_is_checked_without_the_volume_first(self):
        self.run_it()
        self.node(fail=[f"9002|{MOUNT}"])   # the new slot never passes the whole check
        self.run_it()
        scripts = [sc for n, sc in self.node()["scripts"] if n == "hello-9002"]
        first_whole = next(i for i, sc in enumerate(scripts) if MOUNT in sc)
        self.assertTrue(any("systemctl is-active -q hello.service" in sc and MOUNT not in sc
                            for sc in scripts[:first_whole]), "the baked check alone before the volume moved")

    def test_a_new_slot_that_fails_with_the_volume_gives_it_back(self):
        self.run_it()
        self.node(fail=[f"9002|{MOUNT}"])
        self.run_it()   # a guest's ❌ doesn't fail the build
        self.assertEqual(self.node()["moves"], ["9001 scsi1 -> 9002 scsi1", "9002 scsi1 -> 9001 scsi1"])
        self.assertTrue(self.data(9001))
        self.assertIsNone(self.data(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertEqual(self.node()["ha"], {"vm:9001": "started"}, "active again")
        self.assertEqual(self.vm(9001)["cfg"]["onboot"], "1")
        self.assertIn("the data volume back on VM 9001, which runs again", self.alerts()[-1])
        self.assertEqual(self.holds()["hello"]["step"], "handover")
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertNotIn("handover", self.guests()["hello"])

    def test_replicas_that_stay_stop_it_before_anything_is_down(self):
        self.run_it()
        self.node(repl_lazy=True, repl_stuck=True)   # a replication target offline
        self.patch("REPLICA_DROP_POLL", 0)
        self.patch("REPLICA_DROP_WAIT", 0)
        self.run_it()
        self.assertEqual(self.node().get("moves", []), [])
        self.assertTrue(self.data(9001))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertNotIn("qemu/9001/status/shutdown", self.calls(), "never down")
        self.assertIn("nothing stopped", self.alerts()[-1])
        self.assertEqual(self.holds()["hello"]["step"], "handover")
        self.assertNotIn("handover", self.guests()["hello"], "no marker written")
        self.assertEqual(self.guests()["hello"]["active"], 9001)

    def test_a_move_that_fails_leaves_the_volume_where_it_was(self):
        self.run_it()
        self.node(move_fail=True)
        self.run_it()
        self.assertEqual(self.node().get("moves", []), [])
        self.assertTrue(self.data(9001))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertEqual(self.holds()["hello"]["step"], "handover")

    def test_an_old_slot_that_wont_start_says_where_its_volume_may_be(self):
        """A reassign that failed after its rename: the old slot's config names a volume that's gone."""
        self.run_it()
        self.node(move_fail=True, start_fail=[9001])
        self.run_it()
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("stopped", "stopped"))
        alert = self.alerts()[-1]
        self.assertIn("(restore)", alert)
        self.assertIn("VM 9001 isn't running (volume does not exist)", alert)
        self.assertIn("may now be named for VM 9002", alert)
        self.assertIn("destroy neither slot", alert)
        self.assertIn("handover", self.guests()["hello"], "the marker makes the next run try again")
        n = len(self.alerts())
        self.resume()
        self.assertEqual(len(self.alerts()), n + 1)
        self.assertIn("may now be named for VM 9002", self.alerts()[-1], "each run that fails so says it")

    def test_a_volume_found_on_neither_slot_starts_neither(self):
        self.run_it()
        self.node(move_lose=True, fail=[f"9002|{MOUNT}"])   # gone from 9001, on no slot: 9002's check fails
        self.run_it()
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("stopped", "stopped"))
        alert = self.alerts()[-1]
        self.assertIn("(restore)", alert)
        self.assertIn("putting it back failed too", alert)
        self.assertNotIn("still runs", alert, "neither runs")
        self.assertNotIn("Held", alert, "the marker makes the next run try again")
        self.assertIn("handover", self.guests()["hello"], "the marker stays for a look")

    def test_a_handover_cut_off_is_put_back_by_the_next_run(self):
        self.run_it()
        self.run_it()   # 9002 has the volume and runs; as if the run was killed before it recorded that:
        st = self.guests()
        st["hello"] = {"active": 9001, "image": IMG1, "at": "2026-10-16T01:00Z", "previous": None,
                       "handover": {"from": 9001, "to": 9002, "image": IMG2, "at": "2026-10-16T01:00Z"}}
        pk.write_json(pk.guests_path(), st)
        self.node(fail=[f"9002|{MOUNT}"])   # the new slot fails its whole check there: not kept
        out = self.resume()
        self.assertIn("hello: VM 9002 holds the data volume but isn't kept", out)
        self.assertTrue(self.data(9001))
        self.assertIsNone(self.data(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertIn("a handover onto", self.alerts()[-1])
        row = self.guests()["hello"]
        self.assertEqual(row["active"], 9001)
        self.assertNotIn("handover", row)
        self.assertNotIn("hello", self.holds(), "a resume isn't held")

    RULE = "hello-prefer-node3"

    def in_rule(self, resources="vm:9001"):
        """hello's slots in a hand-made node-affinity rule, by default with no other member."""
        self.tree["launch-templates"]["hello"]["haRule"] = self.RULE
        self.node(rules={self.RULE: {"rule": self.RULE, "type": "node-affinity", "resources": resources,
                                     "nodes": "node2:2,node3:3", "digest": "d1"}})

    def rule_members(self):
        r = self.node()["rules"].get(self.RULE)
        return r and r["resources"]

    # https://github.com/sethkor/pvebakery/issues/253: the old slot leaves HA before the new one is in, and Proxmox's
    # purge would delete a rule it's the only member of
    def test_a_handover_keeps_a_rule_the_slot_is_the_only_member_of(self):
        self.in_rule()
        self.run_it()
        for v in (9002, 9001):   # there and back
            rc, out = self.run_it()
            self.assertEqual(rc, 0, out)
            self.assertNotIn("not in HA/replication yet", out)
            self.assertEqual(self.node()["ha"], {f"vm:{v}": "started"})
            self.assertEqual(self.rule_members(), f"vm:{v}", "the new slot in, the old one out")
        self.assertEqual(self.node()["rules"][self.RULE]["nodes"], "node2:2,node3:3", "the same rule")

    def test_a_handover_beside_another_member_leaves_only_the_new_slot_and_it(self):
        self.in_rule("ct:9012,vm:9001")
        self.run_it()
        self.run_it()
        self.assertEqual(self.rule_members(), "ct:9012,vm:9002")
        self.assertNotIn("--purge 0", self.calls(), "it left the rule itself")

    def test_a_handover_keeps_the_rule_on_a_proxmox_without_purge(self):
        self.in_rule()
        self.node(ha_no_purge=True)
        self.run_it()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((self.node()["ha"], self.rule_members()), ({"vm:9002": "started"}, "vm:9002"))

    def test_a_failed_handover_puts_the_old_slot_back_in_its_rule(self):
        self.in_rule()
        self.run_it()
        self.node(fail=[f"9002|{MOUNT}"])
        self.run_it()
        self.assertEqual(self.holds()["hello"]["step"], "handover", "put back")
        self.assertEqual(self.vm(9001)["status"], "running")
        self.assertEqual((self.node()["ha"], self.rule_members()), ({"vm:9001": "started"}, "vm:9001"))

    def test_a_put_back_runs_the_guest_without_a_rule_it_cant_join(self):
        self.in_rule()
        self.run_it()
        st = self.node()
        del st["rules"][self.RULE]   # deleted by hand
        st["fail"] = [f"9002|{MOUNT}"]
        self.node(st)
        _rc, out = self.run_it()
        self.assertIn(f"hello-9001: not in HA rule {self.RULE} (CalledProcessError)", out)
        self.assertEqual(self.holds()["hello"]["step"], "handover", "the put-back worked, not step restore")
        self.assertNotIn("handover", self.guests()["hello"], "the marker cleared")
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertEqual(self.node()["ha"], {"vm:9001": "started"})
        self.in_rule("ct:9012")   # made again by hand: the held template's next run joins it
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 0)
        self.assertIn("hello", self.holds(), "still held")
        self.assertEqual(self.rule_members(), "ct:9012,vm:9001")

    def handed_over_unread(self, members):
        """A handover from 9001, in a rule with <members>, whose leave can't read the rules: the members after it."""
        self.in_rule(members)
        self.run_it()
        real = pk.Guest.ha_rule

        def ha_rule(g, on=True):
            if not on and g.vmid == 9001:
                raise pk.subprocess.CalledProcessError(255, "pvesh")
            return real(g, on)
        self.patch("Guest", type("G", (pk.Guest,), {"ha_rule": ha_rule}))
        _rc, out = self.run_it()
        self.assertIn("the next active slot takes its place", out)
        self.assertEqual(self.node()["ha"], {"vm:9002": "started"})
        return self.rule_members()

    def test_a_handover_that_cant_read_the_rules_keeps_the_rule(self):
        self.assertEqual(self.handed_over_unread("vm:9001"), "vm:9002")

    def test_a_handover_that_cant_read_the_rules_leaves_no_stale_member(self):
        self.assertEqual(self.handed_over_unread("ct:9012,vm:9001"), "ct:9012,vm:9002")

    def test_a_cut_off_handover_put_back_restores_the_rule(self):
        self.in_rule()
        self.handed_twice()
        self.assertEqual(self.rule_members(), "vm:9002", "killed after the new slot joined")
        self.node(fail=[f"9002|{MOUNT}"])
        self.resume()
        self.assertEqual((self.node()["ha"], self.rule_members()), ({"vm:9001": "started"}, "vm:9001"))

    def test_a_cut_off_handover_that_is_kept_joins_the_rule(self):
        self.in_rule()
        self.handed_twice(launched=9002)
        st = self.node()   # killed before the new slot was active: the rule still names the old one, which left HA
        st["ha"] = {}
        st["rules"][self.RULE]["resources"] = "vm:9001"
        self.node(st)
        self.resume(fails=0)
        self.assertEqual((self.node()["ha"], self.rule_members()), ({"vm:9002": "started"}, "vm:9002"))

    def test_a_volume_on_both_slots_is_refused_touching_neither(self):
        self.run_it()
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["cfg"]["scsi1"] = "local-zfs:vm-9001-disk-9,size=1G"   # made by hand
        self.node(st)
        before = len(self.calls())
        self.run_it()
        self.assertIn("both have a data volume", self.alerts()[-1])
        self.assertNotRegex(self.calls()[before:], r"delete /nodes/\S+/qemu/900[12] ", "neither destroyed")
        self.assertTrue(self.data(9001) and self.data(9002))
        self.assertEqual(self.vm(9002)["status"], "running")

    def test_a_first_slot_kept_half_made_is_never_taken_as_the_active_one(self):
        # https://github.com/sethkor/pvebakery/issues/335: it holds the new, blank volume, so the next refresh did
        self.node(fail=["9001|systemctl is-active -q hello.service"],
                  strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        self.run_it()
        self.assertEqual(self.vm(9001)["status"], "stopped")
        self.assertTrue(self.data(9001))
        self.assertEqual(set(self.guests()["hello"]), {"half_made"})
        first = self.alerts()[-1]
        self.node(fail=[])
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, bakery.NOW)
        self.assertIsNone(self.vm(9002), "no slot made to take over from it")
        self.assertEqual(fails, 1, out.getvalue())
        self.assertEqual(self.node()["strays"][OTHER], ["local-zfs:vm-9001-disk-7"])
        alert = self.alerts()[-1]
        self.assertIn("VM 9001 is stopped with a data volume (scsi1), guests.json doesn't record it as the active "
                      "slot, and local-zfs:vm-9001-disk-7", alert)
        self.assertNotIn("still runs", alert)
        self.assertIn("`qm destroy 9001 --purge 1`", first, "the first ❌ says so too")
        st = self.node()   # settled by hand: the volume freed, the half-made slot destroyed
        st["vms"].pop("9001")
        self.node(st)
        self.node(strays={})
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 0, out.getvalue())
        self.assertEqual((self.guests()["hello"]["active"], self.vm(9001)["status"]), (9001, "running"))
        self.assertNotIn("half_made", self.guests()["hello"])

    def keep_9001(self):
        """Slot 9001, made with a new, blank volume, fails and is kept beside a volume that's gone since."""
        self.node(fail=["9001|systemctl is-active -q hello.service"],
                  strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        self.run_it()
        self.assertEqual(self.vm(9001)["status"], "stopped")
        self.assertTrue(self.data(9001))
        self.node(fail=[], strays={})

    def refused_9001(self):
        """The next refresh leaves the half-made 9001 as it is and makes no slot to take over from it."""
        with redirect_stdout(io.StringIO()):
            fails = pk.refresh_all(self.tree, bakery.NOW)
        self.assertIsNone(self.vm(9002), "no slot made to take over from it")
        self.assertEqual(fails, 1)
        self.assertIn("it's recorded there as half-made", self.alerts()[-1])
        self.assertIn("`qm destroy 9001 --purge 1`", self.alerts()[-1])
        self.assertIn('take "9001" out of `half_made` in hello', self.alerts()[-1])

    def test_a_slot_kept_half_made_isnt_the_active_one_once_the_volume_is_gone(self):
        # https://github.com/sethkor/pvebakery/issues/338
        self.keep_9001()
        self.refused_9001()
        st = self.node()   # started by hand: still not the guest
        st["vms"]["9001"]["status"] = "running"
        self.node(st)
        self.refused_9001()
        self.assertIn("VM 9001 is running with a data volume", self.alerts()[-1])

    def test_a_slot_kept_because_its_volumes_couldnt_be_listed_isnt_the_active_one_later(self):
        # https://github.com/sethkor/pvebakery/issues/338
        def refuse(g):
            raise pk.subprocess.CalledProcessError(1, ["pvesh"], "", "storage error")
        self.node(fail=["9001|systemctl is-active -q hello.service"])
        with mock.patch.object(pk.Guest, "unreferenced", refuse):
            self.run_it()
        self.assertTrue(self.data(9001))
        self.node(fail=[])
        self.refused_9001()

    def test_a_half_made_slot_whose_volumes_still_cant_be_listed_is_refused_as_half_made(self):
        def refuse(g):
            raise pk.subprocess.CalledProcessError(1, ["pvesh"], "", "storage error")
        self.keep_9001()
        with mock.patch.object(pk.Guest, "unreferenced", refuse):
            self.refused_9001()
        self.assertIn("The volumes named for it couldn't be listed: copy or free any", self.alerts()[-1])

    def test_a_row_left_by_a_slot_destroyed_by_hand_doesnt_make_a_half_made_one_active(self):
        # https://github.com/sethkor/pvebakery/issues/338
        self.run_it()
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        st = self.node()
        st["vms"].pop("9001")
        self.node(st)
        self.keep_9001()   # the next image, under the VMID the row still has as the active slot
        self.assertEqual(set(self.guests()["hello"]), {"half_made"}, "nothing of the slot that's gone")
        self.refused_9001()

    def test_a_half_made_slot_with_a_blank_volume_never_costs_the_slot_that_runs(self):
        """A dataVolume added to a template whose slot runs without one: the new slot, with a blank volume, fails and
        is kept. Taken as the active one, it would have the next refresh destroy the slot that runs."""
        lt = self.tree["launch-templates"]["hello"]
        volume = lt.pop("dataVolume")
        self.run_it()
        lt["dataVolume"] = volume
        self.node(fail=["9002|systemctl is-active -q hello.service"],
                  strays={OTHER: ["local-zfs:vm-9002-disk-7"]})
        self.run_it()
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertTrue(self.data(9002))
        first = self.alerts()[-1]
        self.node(fail=[])
        self.run_it()
        self.assertEqual((self.vm(9001)["image"], self.vm(9001)["status"]), (IMG1, "running"), "untouched")
        self.assertEqual((self.vm(9002)["image"], self.vm(9002)["status"]), (IMG2, "stopped"))
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertIn("VM 9002 is stopped with a data volume (scsi1)", self.alerts()[-1])
        self.assertIn("`qm destroy 9002 --purge 1`", first)
        self.node(strays={})   # the volume freed, the half-made slot forgotten
        self.run_it()
        self.assertEqual((self.vm(9001)["image"], self.vm(9001)["status"]), (IMG1, "running"), "untouched still")
        alert = self.alerts()[-1]
        self.assertIn("doesn't record it as the active slot, and VM 9001, the recorded one, runs without that volume",
                      alert)
        self.assertIn("`qm disk move 9002 scsi1 --target-vmid 9001 --target-disk scsi1`", alert)
        st = self.node()
        st["vms"].pop("9002")
        self.node(st)
        self.run_it()
        self.assertEqual((self.guests()["hello"]["active"], self.vm(9002)["status"]), (9002, "running"))
        self.assertTrue(self.data(9002))

    def test_a_stopped_slot_with_the_volume_whose_volumes_cant_be_listed_is_left(self):
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        pk.write_json(pk.GUESTS, {})

        def refuse(g):
            raise pk.subprocess.CalledProcessError(1, ["pvesh"], "", "storage error")
        self.patch("Guest", type("Guest", (pk.Guest,), {"unreferenced": refuse}))
        self.run_it()
        self.assertIn("the volumes named for it couldn't be listed to tell whether it's a new slot whose creation "
                      "failed (CalledProcessError). Nothing changed", self.alerts()[-1])
        self.assertIsNone(self.vm(9002))
        self.assertTrue(self.data(9001))

    def test_a_first_slot_kept_before_it_had_a_volume_is_only_the_idle_one(self):
        real = pk.Guest

        def fails(g, *a, **kw):
            real.create_from(g, *a, **kw)
            raise pk.BuildFailed("refresh", "resize", "planted")
        self.node(strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        self.patch("Guest", type("Guest", (real,), {"create_from": fails}))
        self.run_it()
        self.assertIsNone(self.data(9001))
        self.assertIn("is stopped and kept", self.alerts()[-1])
        self.assertNotIn("qm destroy", self.alerts()[-1], "the next refresh makes it again once the volume is gone")
        self.patch("Guest", real)
        self.node(strays={})
        self.run_it()
        self.assertEqual((self.guests()["hello"]["active"], self.vm(9001)["status"]), (9001, "running"))
        self.assertTrue(self.data(9001))

    def test_a_recorded_stopped_slot_beside_a_volume_no_config_names_is_still_the_rollback(self):
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        self.node(strays={OTHER: ["local-zfs:vm-9001-disk-7"]})   # nothing is destroyed: it can stay
        self.run_it()
        self.assertEqual((self.vm(9002)["image"], self.vm(9002)["status"]), (IMG2, "running"))
        self.assertTrue(self.data(9002), "handed over")
        self.assertEqual((self.vm(9001)["image"], self.vm(9001)["status"]), (IMG1, "stopped"))
        self.assertEqual(self.guests()["hello"]["previous"]["vmid"], 9001)

    def test_a_stopped_slot_with_the_volume_whose_record_is_lost_is_still_handed_over_from(self):
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        pk.write_json(pk.GUESTS, {})
        self.run_it()
        self.assertEqual((self.guests()["hello"]["active"], self.vm(9002)["status"]), (9002, "running"))
        self.assertTrue(self.data(9002), "the guest's data, never a new, blank volume")
        self.assertEqual(self.vm(9001)["status"], "stopped")

    def test_a_slot_with_the_volume_left_unused_is_never_destroyed(self):
        # https://github.com/sethkor/pvebakery/issues/106: a reassign cut off can leave the volume as unusedN, which
        # `--destroy-unreferenced-disks` would take with the slot
        self.run_it()
        self.run_it()   # 9002 has the volume; 9001 is the rollback slot
        st = self.node()
        st["vms"]["9001"]["cfg"]["unused0"] = "local-zfs:vm-9001-disk-9"
        self.node(st)
        before = len(self.calls())
        self.run_it()
        self.assertIn("VM 9001 holds local-zfs:vm-9001-disk-9 besides its root disk", self.alerts()[-1])
        self.assertIn("VM 9002 already holds the guest's data volume as scsi1", self.alerts()[-1],
                      "worded for the case")
        self.assertNotRegex(self.calls()[before:], r"delete /nodes/\S+/qemu/9001 ", "not destroyed")
        self.assertEqual(self.vm(9001)["cfg"]["unused0"], "local-zfs:vm-9001-disk-9")
        self.assertEqual((self.vm(9002)["status"], self.guests()["hello"]["active"]), ("running", 9002))

    def test_a_resume_with_the_old_slot_still_running_doesnt_launch_it_again(self):
        # https://github.com/sethkor/pvebakery/issues/106: killed right after the marker was written, the old slot
        # still runs with the volume mounted and its launch command done
        self.tree["launch-templates"]["hello"]["launchCommand"] = "touch /run/hello-launched"
        self.run_it()
        self.run_it()   # 9002 has the volume and runs; 9001 stopped
        st = self.guests()
        st["hello"] = dict(st["hello"], handover={"from": 9002, "to": 9001, "image": IMG3, "at": "2026-10-16T01:00Z"})
        pk.write_json(pk.guests_path(), st)
        before = len(self.node().get("scripts", []))
        self.tree["launch-templates"]["hello"]["enabled"] = False
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 1, out.getvalue())
        self.assertIn("hello-9002: still running with its data volume; its launch command not run again",
                      out.getvalue())
        scripts = [sc for n, sc in self.node()["scripts"][before:] if n == "hello-9002"]
        self.assertFalse([sc for sc in scripts if "touch /run/hello-launched" in sc], "the launch command not again")
        self.assertTrue([sc for sc in scripts if MOUNT in sc], "the whole health check still runs")
        self.assertEqual((self.vm(9002)["status"], self.vm(9001)["status"]), ("running", "stopped"))
        self.assertEqual(self.node().get("moves"), ["9001 scsi1 -> 9002 scsi1"], "the volume never moved")
        self.assertNotIn("handover", self.guests()["hello"])

    def handed_twice(self, **marker):
        """Two runs (9002 has the volume and runs, with the launch command), then guests.json as a run cut off (or one
        that couldn't record) left it: still naming 9001 on image 1, with a handover marker onto image 2 holding
        <marker> too. Returns the row the second run recorded and the scripts run so far."""
        self.tree["launch-templates"]["hello"]["launchCommand"] = LAUNCH
        self.run_it()
        self.run_it()
        st = self.guests()
        row = st["hello"]
        st["hello"] = {"active": 9001, "image": IMG1, "at": "2026-10-16T01:00Z", "previous": None,
                       "handover": dict({"from": 9001, "to": 9002, "image": IMG2, "at": "2026-10-16T01:00Z"}, **marker)}
        pk.write_json(pk.guests_path(), st)
        return row, len(self.node()["scripts"])

    def test_a_handover_done_but_not_recorded_is_kept(self):
        # https://github.com/sethkor/pvebakery/issues/106: guests.json not writable after a handover that worked left
        # the marker; the next run must not move the volume back off a healthy slot
        row, before = self.handed_twice(launched=9002)
        st = self.guests()
        st["hello"]["handover"]["row"] = row
        pk.write_json(pk.guests_path(), st)
        self.resume(fails=0)
        self.assertEqual(self.guests()["hello"], row, "recorded as the run that did it would have")
        self.assertEqual(self.node()["moves"], ["9001 scsi1 -> 9002 scsi1"], "the volume never moved back")
        self.assertEqual((self.vm(9002)["status"], self.vm(9001)["status"]), ("running", "stopped"))
        self.assertFalse(self.launched(9002, before), "its launch command ran in this boot: not again")
        self.assertTrue([sc for n, sc in self.node()["scripts"][before:] if n == "hello-9002" and MOUNT in sc])
        self.assertIn("finished but wasn't recorded: VM 9002 runs it with the data volume", self.posts[-1][1])
        self.assertFalse(self.posts[-1][0], "a ✅, not an alert")

    def test_a_kept_handover_started_without_its_launch_recorded_runs_the_launch_command(self):
        _, before = self.handed_twice(started=9002)   # cut off before its launch command; no row in the marker
        self.resume(fails=0)
        self.assertTrue(self.launched(9002, before))
        row = self.guests()["hello"]
        self.assertEqual((row["active"], row["image"], row["previous"]), (9002, IMG2, {"vmid": 9001, "image": IMG1}))
        self.assertNotIn("handover", row)

    def test_a_kept_handover_the_marker_cant_speak_for_isnt_launched_again(self):
        _, before = self.handed_twice()   # an older marker, or notes that couldn't be written
        self.resume(fails=0)
        self.assertFalse(self.launched(9002, before), "never twice on the live guest")
        self.assertEqual(self.guests()["hello"]["active"], 9002)

    def test_a_new_slot_marked_failed_is_never_kept(self):
        # A put-back that failed before it stopped the new slot leaves it running with the volume: a check that passes
        # now doesn't make it the handover that worked
        self.handed_twice(failed=9002, launched=9002)
        out = self.resume()
        self.assertNotIn("isn't kept", out, "not even checked")
        self.assertTrue(self.data(9001))
        self.assertIsNone(self.data(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))

    def test_a_put_back_cut_off_before_the_launch_command_runs_it(self):
        # https://github.com/sethkor/pvebakery/issues/106: the marker says a put-back started 9002 and its launch
        # command never ran (killed, or HA started it again after a reboot): found running, it gets it now
        self.tree["launch-templates"]["hello"]["launchCommand"] = LAUNCH
        self.run_it()
        self.run_it()
        st = self.guests()
        st["hello"] = dict(st["hello"], handover={"from": 9002, "to": 9001, "image": IMG3, "at": "2026-10-16T01:00Z",
                                                  "started": 9002})
        pk.write_json(pk.guests_path(), st)
        before = len(self.node()["scripts"])
        out = self.resume()
        self.assertNotIn("its launch command not run again", out)
        self.assertTrue(self.launched(9002, before))
        self.assertNotIn("handover", self.guests()["hello"])

    def test_an_old_slot_failing_its_check_in_the_put_back_keeps_the_marker(self):
        self.tree["launch-templates"]["hello"]["launchCommand"] = LAUNCH
        self.run_it()
        self.node(fail=[f"9002|{MOUNT}", f"9001|{MOUNT}"])   # the new slot fails with the volume, the old one too
        self.run_it()
        alert = self.alerts()[-1]
        self.assertIn("(restore)", alert)
        self.assertIn("putting it back failed too", alert)
        self.assertTrue(self.data(9001), "moved back")
        self.assertIsNone(self.data(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"),
                         "left as far as it got, never in use twice")
        self.assertEqual(self.node()["ha"], {"vm:9001": "started"}, "active again before its check: HA has it")
        self.assertEqual(self.vm(9001)["cfg"]["onboot"], "1")
        self.assertNotIn("hello", self.holds(), "step restore isn't held: the marker makes the next run try again")
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        marker = self.guests()["hello"]["handover"]
        self.assertEqual((marker.get("started"), marker.get("launched")), (9001, 9001), "its launch command recorded")
        self.node(fail=[])
        before = len(self.node()["scripts"])
        out = self.resume()   # the next run's put-back: the old slot runs, its launch command already ran
        self.assertIn("hello-9001: still running with its data volume; its launch command not run again", out)
        self.assertFalse(self.launched(9001, before))
        self.assertNotIn("handover", self.guests()["hello"])
        self.assertEqual(self.guests()["hello"]["active"], 9001)

    def test_a_stop_mid_handover_puts_the_volume_back_and_ends_the_run(self):
        self.run_it()
        self.run_it()   # 9002 has the volume
        self.tree["launch-templates"]["hello"]["pin"] = IMG1   # the next refresh hands it to 9001
        self.node(sigterm_on=MOUNT)   # 9001's whole check, after the move: systemd stops the run there
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with redirect_stdout(io.StringIO()), self.assertRaises(pk.BuildFailed) as cm:
                pk.refresh_all(self.tree, bakery.NOW)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.node(sigterm_on="")
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertEqual(self.node()["moves"][-2:], ["9002 scsi1 -> 9001 scsi1", "9001 scsi1 -> 9002 scsi1"],
                         "moved, then put back despite the stop")
        self.assertTrue(self.data(9002))
        self.assertEqual((self.vm(9002)["status"], self.vm(9001)["status"]), ("running", "stopped"))
        self.assertNotIn("handover", self.guests()["hello"], "put back: the marker cleared")
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertIn("guest refresh stopped at hello", self.posts[-1][1])

    def assert_back_on(self, old, new, *says):
        self.assertEqual(self.node()["moves"][-2:], [f"{old} scsi1 -> {new} scsi1", f"{new} scsi1 -> {old} scsi1"])
        self.assertTrue(self.data(old))
        self.assertEqual((self.vm(old)["status"], self.vm(new)["status"]), ("running", "stopped"))
        self.assertNotIn("handover", self.guests()["hello"], "the marker cleared")
        self.assertEqual(self.guests()["hello"]["active"], old)
        self.assertIn("guest refresh stopped at hello: systemd stopped the run", self.posts[-1][1])
        for s in says:
            self.assertIn(s, self.posts[-1][1])

    def test_a_stop_during_the_put_back_after_a_failure_ends_the_run_once_its_done(self):
        self.run_it()
        self.run_it()   # 9002 has the volume
        self.tree["launch-templates"]["hello"]["pin"] = IMG1   # the next refresh hands it to 9001
        self.node(fail=[f"9001|{MOUNT}"])   # 9001's whole check, after the move: an ordinary failure
        self.stopped_at(line="hello: the data volume's handover failed (")
        self.assert_back_on(9002, 9001, "the data volume back on VM 9002, which runs again")

    def test_a_stop_during_a_resumed_put_back_ends_the_run_once_its_done(self):
        self.run_it()
        self.run_it()   # 9002 has the volume; as if the run was killed before it recorded that:
        st = self.guests()
        st["hello"] = {"active": 9001, "image": IMG1, "at": "2026-10-16T01:00Z", "previous": None,
                       "handover": {"from": 9001, "to": 9002, "image": IMG2, "at": "2026-10-16T01:00Z"}}
        pk.write_json(pk.guests_path(), st)
        self.node(fail=[f"9002|{MOUNT}"])   # the new slot fails its whole check there: not kept
        self.stopped_at(line="was cut off; putting it back on VM 9001")
        self.assert_back_on(9001, 9002, "a handover onto", "the data volume back on VM 9001")

    def assert_given_up(self, says):
        """The stop ended the run after the handover was given up: 9002 as it was, with the volume, 9001 stopped."""
        self.assertTrue(self.data(9002))
        self.assertEqual((self.vm(9002)["status"], self.vm(9001)["status"]), ("running", "stopped"))
        self.assertEqual(self.node()["ha"], {"vm:9002": "started"})
        self.assertNotIn("handover", self.guests()["hello"])
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertIn("guest refresh stopped at hello: systemd stopped the run", self.posts[-1][1])
        self.assertIn(says, self.posts[-1][1], "the first failure is named too")

    def test_a_stop_as_a_handover_that_cant_drop_the_replicas_is_given_up_ends_the_run(self):
        # https://github.com/sethkor/pvebakery/issues/229
        self.run_it()
        self.run_it()   # 9002 has the volume
        self.tree["launch-templates"]["hello"]["pin"] = IMG1   # the next refresh hands it to 9001
        self.node(repl_lazy=True, repl_stuck=True)   # a replication target offline
        self.patch("REPLICA_DROP_POLL", 0)
        self.patch("REPLICA_DROP_WAIT", 0)
        self.stopped_at("qemu/9001/status/shutdown")   # give_up stopping the new slot
        self.assert_given_up("replication jobs couldn't be removed")

    def test_a_stop_as_a_handover_that_cant_be_recorded_is_given_up_ends_the_run(self):
        # https://github.com/sethkor/pvebakery/issues/229
        self.run_it()
        self.run_it()
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        real = pk.write_json

        def write(path, state):
            if path == pk.guests_path() and "handover" in state.get("hello", {}):
                raise OSError(30, "Read-only file system")
            return real(path, state)
        self.patch("write_json", write)
        self.stopped_at("create /cluster/replication ")   # the old slot's replication set up again
        self.assertTrue([j for j in self.node()["repl"] if j["id"].startswith("9002-")], "set up despite the stop")
        self.assert_given_up("guests.json not writable")

    def test_the_old_slot_busy_when_asked_again_isnt_stopped(self):
        # https://github.com/sethkor/pvebakery/issues/106: the gate asked before the new slot was made; a session
        # started since is seen just before the handover would stop the old slot
        self.tree["launch-templates"]["hello"]["idleCheck"] = {"command": "/usr/local/bin/idle-probe"}
        self.run_it()   # 9001, a blank volume
        real, asked = pk.idle_probe, []

        def probe(lt, vmid, lxc, log):
            asked.append(vmid)
            return (False, "a session started", True) if asked.count(9001) > 1 else real(lt, vmid, lxc, log)
        self.patch("idle_probe", probe)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(asked.count(9001), 2, "asked again")
        self.assertIn("hello: not refreshed now: VM 9001 isn't idle (a session started)", out)
        self.assertEqual(self.node().get("moves", []), [], "the volume never moved")
        self.assertTrue(self.data(9001))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"),
                         "the new slot kept for a look")
        self.assertNotIn("qemu/9001/status/shutdown", self.calls())
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertNotIn("handover", self.guests()["hello"])

    def test_an_unused_volume_with_no_slot_holding_one_is_refused(self):
        # https://github.com/sethkor/pvebakery/issues/106: the active slot's volume detached (unused0): no new, blank
        # volume for the new slot
        self.run_it()
        st = self.node()
        cfg = st["vms"]["9001"]["cfg"]
        cfg["unused0"] = cfg.pop("scsi1").split(",", 1)[0]
        self.node(st)
        before = len(self.calls())
        self.run_it()
        self.assertIn(f"no slot holds a data volume as scsi1, but VM 9001 holds {cfg['unused0']} as unused0",
                      self.alerts()[-1])
        self.assertIsNone(self.vm(9002), "nothing made")
        self.assertNotIn("qemu/9001/status/shutdown", self.calls()[before:])
        alert = self.alerts()[-1]
        self.assertIn("`qm disk move 9001 unused0 --target-vmid <vmid> --target-disk scsi1`", alert, "a reassign")
        self.assertIn(f"`qm set 9001 --scsi1 {cfg['unused0']}`", alert, "qm set only on the VM it's named for")
        self.assertIn("never `qm set` a volume onto a VMID its name", alert)

    def test_a_volume_on_the_idle_slot_with_none_held_gets_safe_advice(self):
        # Never advise attaching a volume to a VMID its name doesn't name: that slot's destroy would delete it
        self.run_it()
        self.run_it()   # 9002 holds the volume; 9001 is the idle slot
        st = self.node()
        st["vms"]["9001"]["cfg"]["virtio1"] = "local-zfs:vm-9001-disk-7,size=1G"
        del st["vms"]["9002"]["cfg"]["scsi1"]   # neither holds one as scsi1 now
        self.node(st)
        self.run_it()
        alert = self.alerts()[-1]
        self.assertIn("VM 9001 holds local-zfs:vm-9001-disk-7 besides its root disk; not destroying it", alert)
        self.assertIn("`qm disk move 9001 <disk> --target-vmid <vmid> --target-disk scsi1`", alert)
        self.assertIn("never `qm set` a volume onto a VMID its name", alert)
        self.assertNotIn("qm set <vmid> --scsi1", alert, "no attach onto any slot by its VMID alone")
        self.assertEqual(self.vm(9001)["cfg"]["virtio1"], "local-zfs:vm-9001-disk-7,size=1G")

    def test_a_disk_on_another_bus_without_a_data_volume_is_never_destroyed(self):
        lt = self.tree["launch-templates"]["hello"]
        del lt["dataVolume"]
        lt["healthCheck"] = {"baked": "systemctl is-active -q hello.service"}
        self.run_it()
        self.run_it()   # 9002 runs, 9001 is the rollback slot
        st = self.node()
        st["vms"]["9001"]["cfg"]["virtio1"] = "local-zfs:vm-9001-disk-7,size=1G"   # added by hand
        self.node(st)
        before = len(self.calls())
        self.run_it()
        self.assertIn("VM 9001 holds local-zfs:vm-9001-disk-7 besides its root disk; not destroying it, nothing "
                      "changed: the template has no dataVolume", self.alerts()[-1])
        self.assertNotRegex(self.calls()[before:], r"delete /nodes/\S+/qemu/9001 ")

    def test_held_after_a_replica_drop_timed_out_gets_its_replication_back(self):
        # https://github.com/sethkor/pvebakery/issues/106: the job still being removed counted as there when the old
        # slot's replication was set up again; once it's gone, the held template's run makes it again
        self.run_it()
        self.node(repl_lazy=True, repl_stuck=True)
        self.patch("REPLICA_DROP_POLL", 0)
        self.patch("REPLICA_DROP_WAIT", 0)
        self.run_it()
        self.assertEqual(self.holds()["hello"]["step"], "handover")
        st = self.node()
        st["repl"] = [j for j in st["repl"] if not j.get("remove_job")]   # the target back: pvesr finished them
        st["repl_stuck"] = False
        self.node(st)
        self.assertFalse([j for j in st["repl"] if j["id"].startswith("9001-")])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 0)
        self.assertIn("hello", self.holds(), "still held")
        self.assertTrue([j for j in self.node()["repl"] if j["id"].startswith("9001-") and j["target"] == bakery.LOCAL],
                        self.node()["repl"])

    def moved_holder(self):
        """Two runs, then 9002, which holds the volume, moved by HA to node3 (its replication jobs following)."""
        self.node(nodes={bakery.LOCAL: "online", OTHER: "online", "node3": "online"})
        self.run_it()
        self.run_it()
        st = self.node()
        st["vms"]["9002"]["moved_to"] = "node3"
        for j in st.get("repl", []):   # as Proxmox on a migration: the job to the new node now points back
            if j["id"].startswith("9002-") and j["target"] == "node3":
                j["target"] = OTHER
        self.node(st)
        return len(self.calls())

    def test_the_volumes_slot_moved_by_ha_gets_the_new_slot_beside_it(self):
        before = self.moved_holder()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()[before:]
        self.assertIn(f"pvesh delete /nodes/{OTHER}/qemu/9001", c, "the rollback slot destroyed where it was")
        self.assertIn("create /nodes/node3/qemu --vmid 9001", c, "made beside the volume")
        self.assertIn("hello: the new slot is made on node3, beside VM 9002's data volume", out)
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["node"]), ("running", "node3"))
        self.assertIn("local-zfs:vm-9001-", self.data(9001))
        self.assertIsNone(self.data(9002))

    def move_old_slot_meanwhile(self):
        """HA moves 9001, which holds the volume, to node3 while the new slot 9002 is made: once."""
        real, once = pk.Guest.prepare, []

        def prepare(g, *a, **k):
            real(g, *a, **k)
            if g.vmid == 9002 and not once:
                once.append(True)
                st = self.node()
                st["vms"]["9001"]["moved_to"] = "node3"
                for j in st.get("repl", []):   # as Proxmox on a migration: the job to the new node now points back
                    if j["id"].startswith("9001-") and j["target"] == "node3":
                        j["target"] = OTHER
                self.node(st)
        self.patch("Guest", type("Guest", (pk.Guest,), {"prepare": prepare}))

    def test_an_old_slot_ha_moves_while_the_new_one_is_made_stops_nothing(self):
        # https://github.com/sethkor/pvebakery/issues/316: the volume can't follow to another node, so nothing stops
        self.node(nodes={bakery.LOCAL: "online", OTHER: "online", "node3": "online"})
        self.run_it()
        self.move_old_slot_meanwhile()
        before = len(self.calls())
        self.run_it()
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertNotRegex(self.calls()[before:], r"/nodes/\S+/qemu/9001/status/shutdown", "never down")
        self.assertTrue(self.data(9001))
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertNotIn("handover", self.guests()["hello"], "no marker written")
        self.assertTrue([j for j in self.node()["repl"] if j["id"].startswith("9001-")], "still replicated")
        self.assertIn("VM 9001 is on node3 now", self.alerts()[-1])
        self.assertNotIn("hello", self.holds(), "the next run makes the new slot beside it: not held")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 0)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["node"], self.vm(9002)["image"]),
                         ("running", "node3", IMG2))
        self.assertTrue(self.data(9002), "handed over there")

    def test_the_image_missing_beside_the_moved_volume_costs_no_rollback_slot(self):
        # https://github.com/sethkor/pvebakery/issues/106: checked before the idle slot's destroy, not after
        before = self.moved_holder()
        self.node(avail={"node3": 0})   # image 3 can't be cached on node3
        self.run_it()
        c = self.calls()[before:]
        self.assertNotRegex(c, r"delete /nodes/\S+/qemu/9001 ", "the rollback slot kept")
        self.assertNotRegex(c, r"create /nodes/\S+/qemu --vmid 9001", "nothing made")
        self.assertTrue(any(f"{IMG3} isn't in pvebakery:import on node3, where VM 9002 and its data volume are now"
                            in p[1] for p in self.posts), self.posts)
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["image"]), ("stopped", IMG1))
        self.assertEqual((self.vm(9002)["status"], self.guests()["hello"]["active"]), ("running", 9002))


class TwoSlotsDataSchema(bakery.TreeCase):

    def test_every_disk_but_the_root_and_cloud_init_counts(self):
        cfg = {"scsi0": "local-zfs:vm-1-disk-0,size=4G", "ide2": "local-zfs:vm-1-cloudinit,media=cdrom",
               "ide0": "local:iso/x.iso,media=cdrom", "sata0": "local-zfs:vm-1-disk-2",
               "scsi1": "local-zfs:vm-1-disk-6",
               "virtio1": "local-zfs:vm-1-disk-1", "efidisk0": "local-zfs:vm-1-disk-3,efitype=4m",
               "tpmstate0": "local-zfs:vm-1-disk-4,version=v2.0", "unused0": "local-zfs:vm-1-disk-5",
               "net0": "virtio=00:00:5E:00:53:01,bridge=vmbr0", "scsihw": "virtio-scsi-single", "boot": "order=scsi0"}
        self.assertEqual(pk.data_disks(cfg), [f"local-zfs:vm-1-disk-{n}" for n in (3, 2, 6, 4, 5, 1)])

    def test_attach_advice_never_attaches_to_a_vmid_the_name_doesnt_name(self):
        own = pk.attach_advice(9001, "unused0", "local-zfs:vm-9001-disk-5")
        self.assertIn("`qm set 9001 --scsi1 local-zfs:vm-9001-disk-5`", own)
        other = pk.attach_advice(9001, "unused0", "local-zfs:vm-9002-disk-5")   # named for the other slot
        self.assertNotIn("qm set 9001", other)
        self.assertIn("`qm disk move 9001 unused0 --target-vmid <vmid> --target-disk scsi1`", other)

    def test_a_data_put_back_has_its_own_bound_under_the_units_stop_limit(self):
        # https://github.com/sethkor/pvebakery/issues/106: the new slot's shutdown, its replica drop, the move, the
        # old slot's start and agent, the mount and launch command, and the whole health check
        need = (pk.SHUTDOWN_TIMEOUT + 60 + pk.REPLICA_DROP_WAIT + 600 + pk.AGENT_WAIT + 120 + 120
                + pk.HEALTH_TRIES * (60 + pk.HEALTH_WAIT))
        self.assertGreaterEqual(pk.DATA_PUT_BACK_WORST, need)
        self.assertGreaterEqual(pk.PUT_BACK_WORST, pk.DATA_PUT_BACK_WORST)
        self.assertGreaterEqual(pk.STOP_LIMIT, pk.PUT_BACK_WORST)

    def test_a_data_volume_changes_the_rotation_default(self):
        self.assertEqual(pk.rotation_mode({"refresh": "two-slots", "dataVolume": {"sizeGiB": 1}}), "notify")
        self.assertEqual(pk.rotation_mode({"refresh": "two-slots", "dataVolume": {"sizeGiB": 1},
                                           "secretRotation": "auto"}), "auto")

    def test_two_slots_takes_one_with_a_baked_check(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(dataVolume={"sizeGiB": 2, "mountPoint": "/srv/x"}))
        pk.check_all(self.root)
