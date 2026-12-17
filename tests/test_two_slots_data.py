"""A two-slots template's data volume on the stub cluster: a blank one at the first launch, handed from the old slot to
the new one at each refresh, put back when the new slot fails with it or the move fails, never started on either slot
when it can't be found, a handover cut off and put back by the next run (the old slot still running: not launched
again), a volume on both slots refused, a slot holding a volume as unusedN never destroyed, and the volume's slot moved
by HA to another node (the new slot made beside it; the image missing there costs no rollback slot). Run:
tests/run.sh tests/test_two_slots_data.py

hello's slots are VMs 9001/9002 on node2 (RefreshBase); this node is node1."""
import io
from contextlib import redirect_stdout

import bakery
from bakery import OTHER, pk

MOUNT = "mountpoint -q /srv/data"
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
        self.tree["launch-templates"]["hello"]["enabled"] = False   # put back whatever enabled says
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, bakery.NOW), 1, out.getvalue())
        self.assertTrue(self.data(9001))
        self.assertIsNone(self.data(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"))
        self.assertIn("a handover onto", self.alerts()[-1])
        row = self.guests()["hello"]
        self.assertEqual(row["active"], 9001)
        self.assertNotIn("handover", row)
        self.assertNotIn("hello", self.holds(), "a resume isn't held")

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
        self.assertIn("hello-9002: still running with its data volume; its launch command not run again", out.getvalue())
        scripts = [sc for n, sc in self.node()["scripts"][before:] if n == "hello-9002"]
        self.assertFalse([sc for sc in scripts if "touch /run/hello-launched" in sc], "the launch command not again")
        self.assertTrue([sc for sc in scripts if MOUNT in sc], "the whole health check still runs")
        self.assertEqual((self.vm(9002)["status"], self.vm(9001)["status"]), ("running", "stopped"))
        self.assertEqual(self.node().get("moves"), ["9001 scsi1 -> 9002 scsi1"], "the volume never moved")
        self.assertNotIn("handover", self.guests()["hello"])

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

    def test_two_slots_takes_one_with_a_baked_check(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(dataVolume={"sizeGiB": 2, "mountPoint": "/srv/x"}))
        pk.check_all(self.root)
