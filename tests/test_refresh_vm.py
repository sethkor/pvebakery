"""Refreshing VM guests on the stub cluster (first half): two-slots and same-identity swaps, HA and its node-affinity
rules, replication and destroys, up-to-date checks, template drift and forced refreshes, guests HA moved, persistent
GitHub runners, failures and holds, and a same-identity swap cut off part-way and put back by the next run.

hello's guests are VMs 9001/9002 (two slots) and hello-same 9003 (same identity, a data volume), on node2 (RefreshBase
moves them there); this node is node1."""
import datetime
import io
import os
import re
import signal
import subprocess
import sys
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import LOCAL, NOW, OTHER, pk

IMG1, IMG2 = "img-hello-1.0.0-1.qcow2", "img-hello-1.0.0-2.qcow2"
MAC = "00:00:5E:00:53:03"   # hello-same's


class Refresh(bakery.RefreshBase):
    """Build step 5 on the stub node: guests on node2, images distributed there by the build."""

    def setUp(self):
        super().setUp()
        lts = self.tree["launch-templates"]
        for n in ("hello", "hello-same"):   # both in HA and replicated, as these tests expect
            lts[n].update(ha=True, replicate=True)
        lts["hello-same"]["memoryMiB"] = 1024   # the drift tests' baseline

    def refresh_now(self, *only):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW, only)
        return fails, out.getvalue()

    def test_two_slots_first_guest_then_a_swap_with_the_old_kept_stopped(self):
        self.enable("hello")
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["image"]), ("running", IMG1))
        self.assertIn(f"hello refreshed: VM 9001 runs {IMG1}", self.posts[-1][1])
        self.assertEqual(self.vm(9001)["tags"], "pvebakery-guest;lt-hello")
        self.assertEqual(self.run_it()[0], 0)   # build 2: into the other slot
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2))
        self.assertEqual(self.vm(9001)["status"], "stopped", "kept for rollback")
        self.assertEqual(self.vm(9001)["cfg"].get("onboot"), "0", "and not started at boot beside the new one")
        self.assertIn(f"VM 9001 ({IMG1}) stopped for rollback, no downtime", self.posts[-1][1])
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertIn("--ciupgrade 0", self.calls())

    def test_a_new_guest_starts_at_boot_only_once_its_healthy_and_onboot_isnt_rewritten(self):
        # --onboot 1 at create would start a half-made slot beside the active one after a reboot, and the up-to-date
        # pass must not write --onboot 1 on every apply
        self.enable("hello", "hello-same")
        self.assertEqual(self.run_it()[0], 0)   # both on hello's images
        c = self.calls()
        for v in (9001, 9003):
            self.assertRegex(c, rf"create /nodes/{OTHER}/qemu --vmid {v} .*--onboot 0 ", "not at boot while half-made")
            made = c.index(f"--vmid {v} ")
            self.assertLess(c.index("/status/start", made), c.index(f"qemu/{v}/config --onboot 1", made),
                            "started, then healthy, then at boot")
            self.assertEqual(self.vm(v)["cfg"]["onboot"], "1")
        before = len(self.calls())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        c = self.calls()[before:]
        self.assertIn(f"/nodes/{OTHER}/qemu/9001/config", c, "the up-to-date pass ran")
        self.assertNotIn("--onboot", c, "already 1: not written again")

    def test_the_active_slot_is_in_ha_and_replicated_the_retired_one_neither(self):
        self.enable("hello")
        self.run_it()
        st = self.node()
        self.assertEqual(st["ha"], {"vm:9001": "started"})
        self.assertEqual([j["target"] for j in st["repl"] if j["id"].startswith("9001-")], [LOCAL],
                         "a replica on every other online node")
        self.run_it()
        st = self.node()
        self.assertEqual(st["ha"], {"vm:9002": "started"}, "the retired slot left HA before it was stopped")
        self.assertFalse([j for j in st["repl"] if j["id"].startswith("9001-")], "and its replicas went")
        self.assertTrue([j for j in st["repl"] if j["id"].startswith("9002-")])
        c = self.calls().splitlines()
        out_of_ha = next(i for i, x in enumerate(c) if x.startswith("pvesh delete /cluster/ha/resources/vm:9001"))
        stopped = next(i for i, x in enumerate(c) if "qemu/9001/status/shutdown" in x)
        self.assertLess(out_of_ha, stopped)

    RULE = "hello-prefer-node3"

    def in_rule(self, resources="ct:9012,vm:9031"):
        """hello's slots in a hand-made node-affinity rule, beside other guests'."""
        self.tree["launch-templates"]["hello"]["haRule"] = self.RULE
        self.node(rules={self.RULE: {"rule": self.RULE, "type": "node-affinity", "resources": resources,
                                     "nodes": "node2:2,node4:1,node3:3", "digest": "d1"}})

    def rule_members(self):
        return self.node()["rules"][self.RULE]["resources"]

    def test_the_active_slot_joins_its_ha_rule_and_the_retired_one_leaves_it(self):
        self.enable("hello")
        self.in_rule()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.rule_members(), "ct:9012,vm:9031,vm:9001", "the first slot joins, the others kept")
        before = len(self.calls())
        self.assertEqual(self.run_it()[0], 0)   # build 2: 9002 active, 9001 retired
        self.assertEqual(self.rule_members(), "ct:9012,vm:9031,vm:9002", "the retired slot is no member")
        self.assertEqual(self.node()["ha"], {"vm:9002": "started"})
        c = self.calls()[before:].splitlines()
        joined = next(i for i, x in enumerate(c) if f"rules/{self.RULE} " in x and "vm:9002" in x)
        left = next(i for i, x in enumerate(c) if f"rules/{self.RULE} " in x and "vm:9002" in x and "vm:9001" not in x)
        out_of_ha = next(i for i, x in enumerate(c) if x.startswith("pvesh delete /cluster/ha/resources/vm:9001"))
        self.assertLess(joined, left, "both members for the minutes of the swap")
        self.assertLess(left, out_of_ha, "out of the rule before it leaves HA")
        before = len(self.calls())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)   # up to date: nothing written
        self.assertNotRegex(self.calls()[before:], rf"set /cluster/ha/rules/{self.RULE}")
        self.assertEqual(self.run_it()[0], 0)   # build 3: back into slot 9001
        self.assertEqual(self.rule_members(), "ct:9012,vm:9031,vm:9001")

    def test_a_slot_already_in_its_rule_isnt_written_again_and_a_missing_rule_fails_only_the_new_slot(self):
        self.enable("hello")
        self.in_rule("ct:9012,vm:9031,vm:9001")   # put there by hand
        self.assertEqual(self.run_it()[0], 0)
        self.assertNotRegex(self.calls(), rf"set /cluster/ha/rules/{self.RULE}", "already a member: idempotent")
        st = self.node()
        del st["rules"][self.RULE]   # the rule deleted by hand
        self.node(st)
        rc, out = self.run_it()   # build 2: 9002 can't join; it's removed, 9001 runs on
        self.assertIn("guest hello not refreshed: CalledProcessError: no such ha rule", out)
        self.assertIsNone(self.vm(9002), "the half-made slot destroyed; its leave found no rule, nothing to do")
        self.assertEqual(self.vm(9001)["status"], "running")
        self.assertEqual(self.guests()["hello"]["active"], 9001)

    def test_a_failed_rule_leave_still_takes_the_slot_out_of_ha(self):
        """A leave that fails (a digest race, the rules unreadable) never keeps a retired slot in HA."""
        self.enable("hello")
        self.in_rule()
        self.run_it()

        def boom(g, on=True):
            raise subprocess.CalledProcessError(1, "pvesh")
        self.hello_guest(9001, type("G", (pk.Guest,), {"ha_rule": boom})).ha(False)
        self.assertNotIn("vm:9001", self.node()["ha"], "out of HA all the same")

    def test_a_slot_that_is_its_rules_only_member_is_left_to_proxmox(self):
        self.enable("hello")
        self.in_rule("vm:9001")
        self.run_it()
        before = len(self.calls())
        self.hello_guest(9001).ha_rule(False)
        self.assertNotIn("set /cluster/ha/rules", self.calls()[before:], "a rule can't be left empty")
        self.assertEqual(self.rule_members(), "vm:9001")

    def hello_guest(self, vmid, cls=None):
        lt = dict(self.tree["launch-templates"]["hello"], node=OTHER)
        return (cls or pk.Guest)(lt, vmid, pk.Log(os.path.join(self.d, "logs", "x")))

    def test_a_destroy_waits_for_its_replicas_to_be_removed_first(self):
        """`destroy --purge` drops a job deleted but not yet run, and its copies stay on every target; so the jobs are
        run now and waited for, and only then is the guest destroyed."""
        self.enable("hello")
        self.run_it()
        self.assertTrue([j for j in self.node()["repl"] if j["id"].startswith("9001-")])
        self.node(repl_lazy=True)
        self.patch("REPLICA_DROP_POLL", 0)
        self.hello_guest(9001).destroy()
        st = self.node()
        self.assertIsNone(self.vm(9001))
        self.assertFalse([j for j in st["repl"] if j["id"].startswith("9001-")])
        self.assertEqual(st["repl_now"], [[OTHER, "9001-0"]], "pvesr asked on the guest's node")
        c = self.calls().splitlines()
        now = next(i for i, x in enumerate(c) if "replication/9001-0/schedule_now" in x)
        gone = next(i for i, x in enumerate(c) if x.startswith(f"pvesh delete /nodes/{OTHER}/qemu/9001"))
        self.assertLess(now, gone)

    def test_a_destroy_whose_replicas_stay_leaves_the_guest(self):
        self.enable("hello")
        self.run_it()
        self.node(repl_lazy=True, repl_stuck=True)
        self.patch("REPLICA_DROP_POLL", 0)
        self.patch("REPLICA_DROP_WAIT", 0)
        with self.assertRaisesRegex(pk.BuildFailed, "9001-0 not removed"):
            self.hello_guest(9001).destroy()
        self.assertIsNotNone(self.vm(9001), "kept: destroying it now would leave its copies for good")
        self.assertNotIn(f"pvesh delete /nodes/{OTHER}/qemu/9001", self.calls())

    def test_a_destroy_takes_a_container_down_by_its_own_path(self):
        g = self.hello_guest(9011, pk.CtGuest)
        with mock.patch.object(g, "ours", return_value=True), mock.patch.object(g, "ha"), \
                mock.patch.object(g, "drop_replicas"), mock.patch.object(g, "stop"), \
                mock.patch.object(g, "only_its_own") as own, mock.patch.object(pk, "api_task") as task:
            g.destroy()
        own.assert_called_once_with()
        task.assert_called_once_with(OTHER, "delete", f"/nodes/{OTHER}/lxc/9011", "--purge", "1",
                                     "--destroy-unreferenced-disks", "1")

    def test_ha_and_replication_reach_a_guest_already_on_its_image(self):
        self.enable("hello")
        self.tree["launch-templates"]["hello"].update(ha=False, replicate=False)
        self.run_it()   # 9001 made without them
        self.assertFalse(self.node().get("ha"))
        self.tree["launch-templates"]["hello"].update(ha=True, replicate=True)   # a change turns them on
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        st = self.node()
        self.assertEqual(st["ha"], {"vm:9001": "started"}, "without waiting for a new image")
        self.assertTrue([j for j in st["repl"] if j["id"].startswith("9001-")])
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        self.assertEqual(len([j for j in self.node()["repl"] if j["id"].startswith("9001-")]), 1, "no duplicates")

    def test_turning_ha_off_removes_it_from_an_up_to_date_guest(self):
        self.enable("hello")
        self.run_it()
        self.assertEqual(self.node()["ha"], {"vm:9001": "started"})
        self.tree["launch-templates"]["hello"].update(ha=False, replicate=False)
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        st = self.node()
        self.assertEqual(st["ha"], {})
        self.assertFalse([j for j in st["repl"] if j["id"].startswith("9001-")])

    def test_running_images_reads_every_guests_note(self):
        self.enable("hello")
        self.run_it()
        self.assertEqual(pk.running_images(), {"img-hello-1.0.0-1"})
        st = self.node()
        st["vms"]["9001"]["node_down"] = True
        self.node(st)
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertIsNone(pk.running_images(), "a guest on an offline node: unknown, so nothing is deleted")

    def test_an_up_to_date_guest_without_its_note_gets_it(self):
        self.enable("hello")
        self.run_it()
        st = self.node()
        want = st["vms"]["9001"]["cfg"]["description"]
        self.assertEqual(want, "pvebakery-image: img-hello-1.0.0-1")
        st["vms"]["9001"]["cfg"]["description"] = ""   # made without the note
        self.node(st)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(self.node()["vms"]["9001"]["cfg"]["description"], want, "no swap needed")
        before = self.calls()
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        self.assertNotIn("--description", self.calls()[len(before):], "a guest with its note isn't written again")

    def test_an_up_to_date_guest_that_cant_be_reached_isnt_an_alert(self):
        self.enable("hello")
        self.run_it()
        before = len(self.posts)
        st = self.node()
        st["vms"]["9001"]["node_down"] = True   # its node offline: /cluster/resources says "unknown"
        self.node(st)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(len(self.posts), before, "nothing to refresh: no ❌")

    def test_an_up_to_date_guest_gone_from_the_cluster_warns_once_a_day(self):
        # destroyed by hand while guests.json still names it; not a node that's offline
        self.enable("hello")
        self.run_it()
        before = len(self.posts)
        st = self.node()
        del st["vms"]["9001"]
        self.node(st)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
            pk.refresh_all(self.tree, NOW)
        self.assertIn(f"hello: VM 9001 recorded on {IMG1} isn't in the cluster; not refreshed", out.getvalue())
        posts = self.posts[before:]
        self.assertEqual(len(posts), 1, "once a day, not on every apply")
        self.assertTrue(posts[0][0], "an alert")
        self.assertIn(f"VM 9001, on {IMG1} in the pipeline's guests.json, isn't in the cluster", posts[0][1])
        self.assertIsNone(self.vm(9001), "not made again by itself")
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW + datetime.timedelta(days=1))
        self.assertEqual(len(self.posts) - before, 2, "and again the next day while it stays")

    def test_a_gone_guest_without_quorum_posts_no_failure(self):
        # /etc/pve read-only: the warning's record can't be written; an up-to-date guest is still no ❌
        self.enable("hello")
        self.run_it()
        before = len(self.posts)
        st = self.node()
        del st["vms"]["9001"]
        self.node(st)
        real = pk.write_json

        def write_json(path, data):
            if path == pk.daily_path():
                raise OSError(30, "Read-only file system")
            return real(path, data)
        self.patch("write_json", write_json)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0, out.getvalue())
        posts = self.posts[before:]
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("isn't in the cluster. Nothing makes it again until the next image", posts[0][1])
        self.assertIn("hello: the warning's record not written (OSError); it may post again", out.getvalue())

    # ---- template drift: a running guest on its image whose template changed since
    def drift_run(self, at=NOW):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, at), 0, out.getvalue())
        return out.getvalue()

    def test_template_drift_is_warned_once_a_day_and_logged_every_run(self):
        self.enable("hello-same")
        self.run_it()
        before, calls = len(self.posts), len(self.calls())
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048, cores=2)
        out = self.drift_run() + self.drift_run()
        line = f"hello-same: up to date on {IMG1}; template drift: cores 1 → 2, memoryMiB 1024 → 2048"
        self.assertEqual(out.count(line), 2, out)
        posts = self.posts[before:]
        self.assertEqual(len(posts), 1, "once a day, not on every apply")
        self.assertTrue(posts[0][0], "an alert")
        self.assertIn(":warning: guest hello-same: VM 9003 is on its target image, but its config differs from its "
                      "launch template (a template change since it was made, or a change by hand): cores 1 → 2, "
                      "memoryMiB 1024 → 2048.", posts[0][1])
        self.assertIn("`pvebakery refresh hello-same` applies them now with a swap onto the same image (stopped for "
                      "about a minute), or its next image does", posts[0][1])
        self.assertIn(f"/nodes/{OTHER}/qemu/9003/config --current 1", self.calls(),
                      "what it runs with, not what's pending")
        self.assertNotIn("--memory", self.calls()[calls:], "nothing on the guest changes by itself")
        self.assertEqual(self.vm(9003)["image"], IMG1, "and it isn't swapped")
        self.drift_run(NOW + datetime.timedelta(days=1))
        self.assertEqual(len(self.posts) - before, 2, "and again the next day while it stays")

    def test_a_root_disk_smaller_than_the_templates_is_warned_and_only_warned(self):
        # https://github.com/sethkor/pvebakery/issues/316: rootDiskGiB raised since the guest was made, unnoticed
        self.enable("hello-same")
        self.run_it()
        lt = self.tree["launch-templates"]["hello-same"]
        gib = int(pk.disk_gib(self.vm(9003)["cfg"]["scsi0"]))
        lt["rootDiskGiB"] = gib + 4
        posts, calls = len(self.posts), len(self.calls())
        out = self.drift_run() + self.drift_run()
        said = f"VM 9003's root disk is {gib} GiB, smaller than its launch template's rootDiskGiB ({gib + 4})"
        self.assertEqual(out.count(said), 2, out)
        self.assertEqual(len(self.posts) - posts, 1, "once a day")
        self.assertTrue(self.posts[-1][0], "an alert")
        self.assertIn(f":warning: guest hello-same: {said}", self.posts[-1][1])
        self.assertIn("a refresh by name doesn't change it", self.posts[-1][1])
        out = self.forced("hello-same")
        self.assertIn("no template drift, nothing to apply", out, "never a reason to swap")
        c = self.calls()[calls:]
        self.assertNotRegex(c, r"/resize |status/shutdown|import-from")

    def test_a_root_disk_as_big_as_the_templates_or_bigger_isnt_warned(self):
        self.enable("hello-same")
        self.run_it()
        gib = int(pk.disk_gib(self.vm(9003)["cfg"]["scsi0"]))
        posts = len(self.posts)
        for want in (gib, gib - 1, None):
            self.tree["launch-templates"]["hello-same"].update(rootDiskGiB=want)
            if want is None:
                del self.tree["launch-templates"]["hello-same"]["rootDiskGiB"]
            self.assertNotIn("root disk is", self.drift_run(), want)
        self.assertEqual(self.posts[posts:], [])

    # ---- a volume named for a VM that its config doesn't have: Proxmox's destroy takes it too
    def rollback_slot(self, **node):
        """hello on 9002 from image 2, 9001 its stopped rollback slot; <node>: the node's state set then."""
        self.enable("hello")
        self.run_it()
        self.run_it()
        self.node(**node)

    def test_a_volume_no_config_names_stops_a_slots_destroy(self):
        # https://github.com/sethkor/pvebakery/issues/315: --destroy-unreferenced-disks took it without a word
        self.rollback_slot(strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        before = len(self.calls())
        self.run_it()
        self.assertEqual((self.vm(9001) or {}).get("image"), IMG1, "the rollback slot stays")
        self.assertEqual(self.node()["strays"][OTHER], ["local-zfs:vm-9001-disk-7"], "and so does the volume")
        self.assertEqual((self.vm(9002)["status"], self.guests()["hello"]["active"]), ("running", 9002))
        self.assertNotRegex(self.calls()[before:], r"(delete|set) /nodes/\S+/qemu/900|900[12]/status/(shutdown|start)",
                            "nothing changed")
        alert = self.posts[-1][1]
        self.assertIn("local-zfs:vm-9001-disk-7", alert)
        self.assertIn("`qm set <vmid> --scsiN <storage>:0,import-from=local-zfs:vm-9001-disk-7` copies it", alert,
                      "how to keep it")
        self.assertNotIn("rescan", alert, "it'd be in the config, and gone with a worker or a template")
        self.assertIn("`pvesm free local-zfs:vm-9001-disk-7`", alert, "and how not to")
        self.assertNotIn("hello", self.holds(), "the next refresh looks again")
        self.node(strays={})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(self.vm(9001)["image"], "img-hello-1.0.0-3.qcow2")

    def test_a_new_slot_that_fails_beside_a_volume_no_config_names_is_stopped_and_kept(self):
        self.enable("hello")
        self.run_it()
        self.node(fail=["9002|systemctl is-active -q hello.service"], strays={OTHER: ["local-zfs:vm-9002-disk-7"]})
        self.run_it()
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"),
                         "never left running beside the active one")
        self.assertEqual(self.node()["strays"][OTHER], ["local-zfs:vm-9002-disk-7"])
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("(health check)", alert)
        self.assertIn("The new slot is stopped and kept: VM 9002 not destroyed: local-zfs:vm-9002-disk-7", alert)

    def test_a_new_slot_that_fails_is_stopped_when_its_volumes_cant_be_listed(self):
        self.enable("hello")
        self.run_it()
        self.node(fail=["9002|systemctl is-active -q hello.service"])

        def refuse(g):
            raise subprocess.CalledProcessError(1, ["pvesh"], "", "storage error")
        self.patch("Guest", type("Guest", (pk.Guest,), {"unreferenced": refuse}))
        out = self.run_it()[1]
        self.assertEqual((self.vm(9001)["status"], self.vm(9002)["status"]), ("running", "stopped"), out)
        self.assertIn("the volumes named for it couldn't be listed (CalledProcessError)", out)

    def test_a_first_creation_that_fails_beside_one_says_the_vm_was_kept(self):
        self.enable("hello-same")
        self.node(fail=["9003|mountpoint -q /srv/data"],
                  strays={n: ["local-zfs:vm-9003-disk-7"] for n in (LOCAL, OTHER)})
        self.run_it()
        self.assertEqual(self.vm(9003)["status"], "stopped")
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("Nothing ran before it: the half-made VM 9003 is stopped and kept: VM 9003 not destroyed: "
                      "local-zfs:vm-9003-disk-7", alert)
        self.assertIn("`qm destroy 9003 --purge 1`", alert)
        self.assertNotIn("is removed", alert)
        disk = self.vm(9003)["cfg"]["scsi0"]
        self.node(fail=[])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 1)
        self.assertIn("guests.json records VM 9003 as half-made, and local-zfs:vm-9003-disk-7", self.posts[-1][1])
        self.assertNotIn("still runs", self.posts[-1][1])
        self.assertEqual((self.vm(9003)["status"], self.vm(9003)["cfg"]["scsi0"]), ("stopped", disk),
                         "never swapped as if it were the guest")

    def kept_same(self):
        """hello-same's VM 9003, its first creation failed and kept beside a volume that's gone since."""
        self.enable("hello-same")
        self.node(fail=["9003|mountpoint -q /srv/data"], strays={OTHER: ["local-zfs:vm-9003-disk-7"]})
        self.run_it()
        self.assertEqual(self.vm(9003)["status"], "stopped")
        self.node(fail=[], strays={})

    def test_a_same_identity_vm_kept_half_made_is_never_the_guest_until_its_destroyed(self):
        # https://github.com/sethkor/pvebakery/issues/338
        self.kept_same()
        disk = self.disk_of_same()
        fails, _ = self.refresh_now()
        self.assertEqual((fails, self.vm(9003)["status"], self.disk_of_same()), (1, "stopped", disk), "not swapped")
        alert = self.posts[-1][1]
        self.assertIn("guests.json records VM 9003 as half-made", alert)
        self.assertIn("`qm destroy 9003 --purge 1`", alert)
        self.assertNotIn("still runs", alert)
        self.assertNotIn("hello-same", self.holds())
        st = self.node()
        st["vms"].pop("9003")
        self.node(st)
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.vm(9003)["status"], "running")
        row = self.guests()["hello-same"]
        self.assertEqual((row["active"], "half_made" in row), (9003, False))

    def test_a_row_left_by_a_vm_destroyed_by_hand_doesnt_make_a_half_made_one_the_guest(self):
        # https://github.com/sethkor/pvebakery/issues/338
        self.enable("hello-same")
        self.run_it()
        st = self.node()
        st["vms"].pop("9003")
        self.node(st)
        self.kept_same()   # the next image's first creation, under the VMID the row still has
        self.assertEqual(set(self.guests()["hello-same"]), {"half_made"}, "nothing of the VM that's gone")
        disk = self.disk_of_same()
        fails, _ = self.refresh_now()
        self.assertEqual((fails, self.vm(9003)["status"], self.disk_of_same()), (1, "stopped", disk), "not swapped")
        self.assertIn("guests.json records VM 9003 as half-made", self.posts[-1][1])

    def test_a_half_made_slot_under_a_gone_active_slots_vmid_never_costs_the_rollback(self):
        # https://github.com/sethkor/pvebakery/issues/338
        self.enable("hello")
        for _ in range(3):
            self.run_it()   # 9001 active on image 3, 9002 its rollback on image 2
        st = self.node()
        st["vms"].pop("9001")
        self.node(st)
        self.node(fail=["9001|systemctl is-active -q hello.service"], strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        self.run_it()
        self.assertEqual(self.vm(9001)["status"], "stopped")
        self.assertEqual(list(self.guests()["hello"]["half_made"]), ["9001"])
        self.node(fail=[], strays={})
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual((self.vm(9002) or {}).get("image"), IMG2, "the rollback, not destroyed")
        self.assertEqual(self.vm(9001)["status"], "running", "made again by itself: it holds no data volume")
        row = self.guests()["hello"]
        self.assertEqual((row["active"], "half_made" in row), (9001, False))

    def test_a_slot_recorded_without_its_creation_time_is_never_destroyed(self):
        """It may be another VM, restored there since: refused, stopped or running, until it's settled by hand."""
        def unread(g):
            raise subprocess.CalledProcessError(1, ["pvesh"], "", "planted")
        self.enable("hello")
        self.node(fail=["9001|systemctl is-active -q hello.service"], strays={OTHER: ["local-zfs:vm-9001-disk-7"]})
        with mock.patch.object(pk, "creation_time", unread):
            self.run_it()
        self.assertEqual(self.guests()["hello"], {"half_made": {"9001": None}})
        self.node(fail=[], strays={})
        for status in ("stopped", "running"):
            with self.subTest(status):
                st = self.node()
                st["vms"]["9001"].update(status=status, restored=True)
                self.node(st)
                self.assertEqual(self.refresh_now()[0], 1)
                vm = self.vm(9001) or {}
                self.assertEqual((vm.get("restored"), vm.get("status")), (True, status), "untouched")
                self.assertIsNone(self.vm(9002))
                self.assertIn("recorded as half-made without its creation time", self.posts[-1][1])
                self.assertIn(f"row in {pk.guests_path()} (root)", self.posts[-1][1])
        pk.write_json(pk.guests_path(), {"hello": {"half_made": {}}})   # as the ❌ says: running, and taken out
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertTrue(self.vm(9001).get("restored"), "taken as the active slot: now the rollback")
        self.assertEqual(self.guests()["hello"]["active"], 9002)

    def test_a_vm_restored_under_a_half_made_ones_vmid_isnt_half_made(self):
        self.kept_same()
        st = self.node()
        st["vms"]["9003"]["cfg"]["meta"] = "creation-qemu=10.1.2,ctime=1600000000"   # another VM: made at another time
        self.node(st)
        self.assertEqual(self.refresh_now()[0], 0)
        self.assertEqual(self.vm(9003)["status"], "running")
        self.assertNotIn("half_made", self.guests()["hello-same"])

    def test_a_half_made_vm_that_cant_be_recorded_is_said_so(self):
        self.run_it()
        real = pk.write_json

        def write_json(path, data):
            if path == pk.guests_path():
                raise OSError(30, "Read-only file system")
            return real(path, data)
        with mock.patch.object(pk, "write_json", write_json):
            self.kept_same()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guests.json couldn't be written, so it isn't recorded as half-made: destroy VM 9003 before",
                      alert)
        self.assertNotIn("hello-same", pk.load_json(pk.guests_path()))

    def test_a_half_made_vm_whose_destroy_fails_is_recorded_too(self):
        self.enable("hello-same")
        self.node(fail=["9003|mountpoint -q /srv/data"])

        def destroy(g):
            raise RuntimeError("planted")
        with mock.patch.object(pk.Guest, "destroy", destroy):
            self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("the half-made VM 9003 may still be there, even running: cleaning it up failed (RuntimeError",
                      alert)
        self.assertIn("`qm destroy 9003 --purge 1`", alert)
        self.assertNotIn("is removed", alert)
        self.node(fail=[])
        self.assertEqual(self.refresh_now()[0], 1)
        self.assertIn("guests.json records VM 9003 as half-made", self.posts[-1][1])

    def test_a_half_made_vm_is_refused_while_its_volumes_and_creation_time_cant_be_read(self):
        def refuse(*a):
            raise subprocess.CalledProcessError(1, ["pvesh"], "", "storage error")
        with mock.patch.object(pk, "creation_time", refuse):
            self.kept_same()
        self.assertEqual(self.guests()["hello-same"], {"half_made": {"9003": None}})
        with mock.patch.object(pk.Guest, "unreferenced", refuse):
            self.assertEqual(self.refresh_now()[0], 1)
        self.assertIn("guests.json records VM 9003 as half-made: its creation failed", self.posts[-1][1])
        self.assertEqual(self.vm(9003)["status"], "stopped")

    def disk_of_same(self):
        return self.vm(9003)["cfg"]["scsi0"]

    def test_a_volume_on_another_storage_stops_it_too(self):
        self.rollback_slot(storages=[{"storage": "slow", "type": "zfspool", "pool": "tank/slow"}],
                           strays={OTHER: ["slow:vm-9001-disk-0"]})   # the root disk's name, on another pool
        self.run_it()
        self.assertEqual((self.vm(9001) or {}).get("image"), IMG1)
        self.assertIn("slow:vm-9001-disk-0", self.posts[-1][1])

    def test_its_own_volumes_dont_stop_a_slots_destroy(self):
        """The root disk seen again through a second storage ID on the same pool, and another node's volumes (a
        replica left there), aren't strays."""
        self.rollback_slot(storages=[{"storage": "same", "type": "zfspool", "pool": "rpool/data"},
                                     {"storage": "off", "type": "nfs", "active": 0}],
                           strays={OTHER: ["same:vm-9001-disk-0", "local-zfs:vm-9001-disk-0"],
                                   LOCAL: ["local-zfs:vm-9001-disk-3"]})
        self.run_it()
        self.assertEqual(self.vm(9001)["image"], "img-hello-1.0.0-3.qcow2", self.posts[-1][1])

    def test_the_scheduled_run_never_sets_a_vms_size(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(cores=2, memoryMiB=2048)
        calls = len(self.calls())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW, rotate=True), 0)
        self.assertIn("Nothing changes a running guest by itself", self.posts[-1][1])
        self.assertNotIn("--memory", self.calls()[calls:])

    def test_no_drift_no_warning(self):
        self.enable("hello", "hello-same")
        self.run_it()
        before = len(self.posts)
        out = self.drift_run()
        self.assertNotIn("drift", out)
        self.assertEqual(self.posts[before:], [])

    def test_network_and_name_drift_on_a_two_slots_guest_reads_the_active_slot(self):
        self.enable("hello")
        self.run_it()
        self.run_it()   # build 2: 9002 active, 9001 kept stopped
        before = len(self.posts)
        lt = self.tree["launch-templates"]["hello"]
        lt.update(guestName="hi", network=dict(lt["network"], vlan=200, macs=["00:00:5E:00:53:01",
                                                                            "00:00:5E:00:53:02"]))
        out = self.drift_run()
        self.assertIn(f"hello: up to date on {IMG2}; template drift: network.vlan none → 200, "
                      "network.mac none → 00:00:5E:00:53:02, name hello-9002 → hi-9002", out)
        self.assertIn("`pvebakery refresh hello` applies them now with no downtime (a new slot from the same image)",
                      self.posts[before][1])

    def test_a_template_whose_vmids_changed_is_drift_not_a_failed_check(self):
        self.enable("hello")
        self.run_it()   # 9001 active
        lt = self.tree["launch-templates"]["hello"]
        lt.update(vmids=[9005, 9006], network=dict(lt["network"], macs=["00:00:5E:00:53:05", "00:00:5E:00:53:06"]))
        self.assertIn(f"hello: up to date on {IMG1}; template drift: vmids 9001 → [9005, 9006]", self.drift_run())

    def test_daily_json_is_written_only_when_a_warning_posts(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        self.drift_run()
        writes = []
        real = pk.write_json
        self.patch("write_json", lambda path, data: writes.append(path) or real(path, data))
        self.drift_run()
        self.assertNotIn(pk.daily_path(), writes, "posted already today: daily.json left as it is")

    def test_a_static_address_and_gateway_are_compared_with_ipconfig0(self):
        self.enable("hello-same")
        lt = self.tree["launch-templates"]["hello-same"]
        lt["network"] = {k: v for k, v in lt["network"].items() if k != "gateway"} | {"address": "dhcp"}
        self.run_it()   # made with dhcp
        lt["network"] = dict(lt["network"], address="192.0.2.60/24", gateway="192.0.2.1")
        self.assertIn("template drift: network.address dhcp → 192.0.2.60/24, network.gateway none → 192.0.2.1",
                      self.drift_run())

    def test_settings_the_template_doesnt_make_and_a_mac_in_lower_case_arent_drift(self):
        self.enable("hello-same")
        self.run_it()
        st = self.node()
        c = st["vms"]["9003"]["cfg"]
        net0 = c["net0"].replace(f"virtio={MAC}", f"virtio={MAC.lower()}") + ",firewall=1"
        self.assertIn(f"virtio={MAC.lower()},", net0, "the MAC really is in lower case")
        c["net0"] = net0
        self.node(st)
        self.assertNotIn("drift", self.drift_run())
        c["net0"] = net0.replace("virtio=", "e1000e=")   # another NIC model: its value is still the MAC
        self.node(st)
        self.assertNotIn("drift", self.drift_run())

    def test_a_config_drift_cant_read_is_a_log_line_not_a_failure(self):
        self.enable("hello-same")
        self.run_it()
        st = self.node()
        st["vms"]["9003"]["cfg"]["memory"] = "lots"
        self.node(st)
        before = len(self.posts)
        out = self.drift_run()
        self.assertIn("hello-same: up to date; template drift not checked (ValueError)", out)
        self.assertEqual(self.posts[before:], [])

    # ---- a forced refresh applies template drift
    def forced(self, name, rc=0):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW, (name,), force=True), rc, out.getvalue())
        return out.getvalue()

    def test_a_forced_refresh_swaps_a_drifted_same_identity_vm_onto_the_same_image(self):
        self.enable("hello-same")
        self.run_it()
        first = self.vm(9003)["cfg"]["scsi0"].split(",")[0]
        lt = self.tree["launch-templates"]["hello-same"]
        lt.update(memoryMiB=2048, guestName="hs")
        lt["network"] = dict(lt["network"], vlan=200)
        st = self.node()
        st["vms"]["9003"]["cfg"]["net0"] += ",firewall=1"   # set by hand: a swap keeps it
        self.node(st)
        before = len(self.calls())
        self.drift_run()   # an apply: warned, not swapped
        self.assertNotIn("qemu/9003/status/shutdown", self.calls()[before:])
        out = self.forced("hello-same")
        self.assertIn("hello-same: up to date, but memoryMiB 1024 → 2048, network.vlan none → 200, name "
                      "hello-same-9003 → hs-9003: swapped onto the same image to apply them (asked for by name)", out)
        c = self.vm(9003)["cfg"]
        self.assertEqual((c["memory"], c["net0"], c["name"]),
                         ("2048", f"virtio={MAC},bridge=vmbr0,firewall=1,tag=200", "hs-9003"))
        self.assertEqual(c["ipconfig0"], "ip=192.0.2.13/24,gw=192.0.2.1", "unchanged: not drifted")
        self.assertRegex(self.calls(), r"qemu/9003/config --scsi0 \S+import-from=pvebakery:import/"
                                       r"img-hello-1.0.0-1.qcow2\S* --memory 2048 --net0 \S+ --name hs-9003",
                         "the same image, the fields in the same call")
        self.assertIn(first, [v for k, v in c.items() if k.startswith("unused")], "the old disk kept for rollback")
        self.assertIn("memoryMiB 1024 → 2048, network.vlan none → 200, name hello-same-9003 → hs-9003 applied",
                      self.posts[-1][1])
        self.assertNotIn("swap", self.guests()["hello-same"])
        self.assertNotIn("drift", self.drift_run(), "nothing left to warn about")

    def test_a_cpu_weight_goes_in_with_a_swap_and_is_put_back_with_it(self):
        self.enable("hello-same")
        self.run_it()
        self.assertNotIn("--cpuunits", self.calls(), "none in the template: Proxmox's default")
        lt = self.tree["launch-templates"]["hello-same"]
        lt["cpuUnits"] = 50
        self.assertIn("template drift: cpuUnits 100 → 50", self.drift_run())
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.forced("hello-same", rc=1)
        self.assertNotIn("cpuunits", self.vm(9003)["cfg"], "no line before, none after the put-back")
        self.node(fail=[])
        self.forced("hello-same")
        self.assertEqual(self.vm(9003)["cfg"]["cpuunits"], "50")
        self.assertIn("cpuUnits 100 → 50 applied", self.posts[-1][1])
        self.assertNotIn("drift", self.drift_run())

    def test_a_forced_refresh_with_no_drift_does_nothing(self):
        self.enable("hello-same")
        self.run_it()
        before, posts = len(self.calls()), len(self.posts)
        out = self.forced("hello-same")
        self.assertIn("hello-same: up to date; no template drift, nothing to apply", out)
        c = self.calls()[before:]
        self.assertNotIn("status/shutdown", c)
        self.assertNotIn("import-from", c)
        self.assertEqual(self.posts[posts:], [])

    def test_a_new_image_swap_applies_drift_to_a_same_identity_vm_too(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(cores=2)
        self.run_it()   # image 2, an ordinary refresh
        self.assertEqual(self.vm(9003)["cfg"]["cores"], 2)
        self.assertIn(f"runs {IMG2} (was {IMG1})", self.posts[-1][1])
        self.assertIn("cores 1 → 2 applied", self.posts[-1][1])

    def test_a_forced_swap_that_fails_puts_the_config_back_and_isnt_held(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.forced("hello-same", rc=1)
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "1024", "put back with its old disk")
        self.assertEqual(self.vm(9003)["status"], "running")
        self.assertNotIn("hello-same", self.holds(), "a forced swap onto the same image is never held")
        self.assertNotIn("Held:", self.posts[-1][1])
        self.node(fail=[])
        out = self.drift_run()
        self.assertIn("template drift: memoryMiB 1024 → 2048", out, "the up-to-date pass runs, and warns again")

    def test_a_held_guest_forced_by_name_gets_its_image_and_the_drift(self):
        self.enable("hello-same")
        self.run_it()
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.run_it()   # image 2 fails its check: held
        self.assertIn("hello-same", self.holds())
        self.node(fail=[])
        hold = self.holds()["hello-same"]
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        with mock.patch.object(pk, "template_hash", return_value=hold["template"]):   # the hold stays as it is
            self.assertIn("refresh hello-same: held since", self.drift_run())
            out = self.forced("hello-same")
        self.assertIn("refresh hello-same: its hold ended", out)
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2)
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "2048")

    def test_a_forced_refresh_swaps_a_drifted_two_slots_guest_into_its_other_slot(self):
        self.enable("hello")
        self.run_it()   # 9001 active
        self.tree["launch-templates"]["hello"].update(memoryMiB=2048)
        out = self.forced("hello")
        self.assertIn("swapped onto the same image", out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"], self.vm(9002)["cfg"]["memory"]),
                         ("running", IMG1, "2048"))
        self.assertEqual(self.vm(9001)["status"], "stopped", "the old slot kept for rollback")
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertIn("no downtime; memoryMiB 1024 → 2048 applied", self.posts[-1][1])

    def test_a_forced_refresh_of_a_template_whose_vmids_changed_swaps_nothing(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(vmids=[9007])
        before = len(self.calls())
        self.assertIn("hello-same: VM 9003 is no longer in the template's vmids", self.forced("hello-same"))
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertIn("vmids 9003 → [9007]", self.posts[-1][1])
        self.assertIn("a new VMID is a new guest, which no refresh makes", self.posts[-1][1])
        self.assertNotIn("pvebakery refresh", self.posts[-1][1], "not offered: it can't apply that")

    def test_a_forced_swap_whose_drift_cant_be_read_again_isnt_stopped(self):
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        before = len(self.calls())
        with mock.patch.object(pk, "drift_config", side_effect=ValueError("bad")):   # only the swap's read
            self.forced("hello-same", rc=1)
        self.assertNotIn("qemu/9003/status/shutdown", self.calls()[before:])
        self.assertIn("guest hello-same not refreshed (drift)", self.posts[-1][1])
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "1024")

    def test_a_forced_swap_whose_drift_has_gone_by_the_second_read_does_nothing(self):
        # fixed by hand between forced_drift's read and the swap's: nothing to apply, so no ❌
        self.enable("hello-same")
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        before, posts = len(self.calls()), len(self.posts)
        with mock.patch.object(pk, "drift_config", return_value=({}, {}, [])):   # only the swap's read
            out = self.forced("hello-same")
        self.assertIn("hello-same: up to date; the template drift has gone since it was read", out)
        self.assertNotIn("qemu/9003/status/shutdown", self.calls()[before:])
        self.assertEqual(self.posts[posts:], [])

    def test_the_check_follows_a_guest_ha_moved(self):
        self.enable("hello")
        self.tree["launch-templates"]["hello"].update(ha=False, replicate=False)
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["moved_to"] = "node3"
        self.node(st)
        self.tree["launch-templates"]["hello"].update(ha=True, replicate=True)
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        c = self.calls()
        self.assertIn("/nodes/node3/qemu/9001/config", c, "asked where it runs now")

    def test_replication_turned_on_for_a_guest_ha_moved_skips_the_node_it_runs_on(self):
        # replicate() runs as the node the guest is on now, not the template's
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.enable("hello")
        self.tree["launch-templates"]["hello"].update(ha=False, replicate=False)
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["vms"]["9001"]["moved_to"] = "node3"
        self.node(st)
        self.tree["launch-templates"]["hello"].update(ha=True, replicate=True)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(sorted(j["target"] for j in self.node()["repl"] if j["id"].startswith("9001-")),
                         sorted([LOCAL, OTHER]), "every other online node, the template's included")

    def test_an_up_to_date_guest_the_cluster_cant_place_is_left_without_an_alert(self):
        # /cluster/resources failing is no ❌ for a guest that needs nothing
        self.enable("hello")
        self.assertEqual(self.run_it()[0], 0)
        real = pk.pvesh_json

        def pvesh_json(*a, **kw):
            if a[:2] == ("get", "/cluster/resources"):
                raise subprocess.TimeoutExpired("pvesh", 60)
            return real(*a, **kw)
        before, posts = len(self.calls()), len(self.posts)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(pk, "pvesh_json", pvesh_json), \
                mock.patch.object(pk, "gone_from_cluster") as gone:
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0, out.getvalue())
        self.assertIn("hello: up to date; where it runs not read (TimeoutExpired), so HA/replication and files not "
                      "checked; the next apply tries", out.getvalue())
        self.assertEqual(self.posts[posts:], [], "no ❌, nothing to refresh")
        gone.assert_not_called()
        self.assertNotRegex(self.calls()[before:], r"qemu/900[12]|/cluster/(ha|replication)", "nothing touched")

    def test_a_swap_with_both_slots_on_the_template_node_acts_only_there(self):
        self.enable("hello")
        self.run_it()
        before = len(self.calls())
        rc, out = self.run_it()
        self.assertEqual(rc, 0)
        c = self.calls()[before:]
        self.assertIn(f"create /nodes/{OTHER}/qemu --vmid 9002", c)
        self.assertIn(f"/nodes/{OTHER}/qemu/9001/status/shutdown", c)
        self.assertNotRegex(c, rf"/nodes/(?!{OTHER}/)[^/ ]+/qemu/900[12]", "no other node asked about a slot")
        self.assertNotIn("HA moved it", out)

    def test_a_slot_ha_moved_is_retired_and_later_destroyed_where_it_is(self):
        # the active slot failed over to another node: the refresh must read its config there
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.enable("hello")
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["moved_to"] = "node3"   # HA failed the active slot over
        self.node(st)
        before = len(self.calls())
        rc, out = self.run_it()   # build 2: the new slot on the template's node
        self.assertEqual(rc, 0, out)
        c = self.calls()[before:]
        self.assertRegex(c, rf"create /nodes/{OTHER}/qemu --vmid 9002 .*import-from=pvebakery:import/"
                            r"img-hello-1\.0\.0-2\.qcow2", "the new slot imported on the template's node")
        self.assertEqual(sorted(j["target"] for j in self.node()["repl"] if j["id"].startswith("9002-")),
                         sorted([LOCAL, "node3"]), "replicated to every other node, never its own")
        self.assertIn("/nodes/node3/qemu/9001/status/shutdown", c, "the old one stopped where it runs")
        self.assertNotIn(f"/nodes/{OTHER}/qemu/9001", c, "never looked for on the template's node")
        self.assertIn(f"hello-9001: on node3, not the template's {OTHER} (HA moved it); handled there", out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["node"]), ("running", OTHER))
        self.assertEqual(self.vm(9001)["status"], "stopped", "kept for rollback, on node3")
        self.assertIn(f"VM 9001 ({IMG1}) stopped for rollback", self.posts[-1][1])
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        before = len(self.calls())
        self.assertEqual(self.run_it()[0], 0)   # build 3: the rollback copy on node3 is the idle slot now
        c = self.calls()[before:]
        self.assertIn("pvesh delete /nodes/node3/qemu/9001", c, "destroyed on the node it's on")
        self.assertIn(f"create /nodes/{OTHER}/qemu --vmid 9001", c, "and made again on the template's node")
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["node"]), ("running", OTHER))

    def test_a_slot_whose_node_is_offline_touches_neither_slot(self):
        self.enable("hello")
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["node_down"] = True   # its node offline: /cluster/resources says "unknown"
        self.node(st)
        before = len(self.calls())
        self.run_it()
        c = self.calls()[before:]
        self.assertNotIn(f"create /nodes/{OTHER}/qemu --vmid", c, "no new slot")
        self.assertNotRegex(c, r"qemu/900[12]/status/(shutdown|stop)|delete /nodes/[^ ]+/qemu/900[12]",
                            "nothing stopped or destroyed")
        self.assertIn("VM 9001's node is offline; not touching either slot", self.posts[-1][1])
        self.assertEqual(self.guests()["hello"]["active"], 9001)

    def test_the_template_node_offline_refreshes_nothing_with_a_clear_message(self):
        self.enable("hello")
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["moved_to"] = LOCAL   # HA moved it off the template's node, which then went down
        self.node(st)
        self.node(nodes={LOCAL: "online", OTHER: "offline"})
        before = len(self.calls())
        self.run_it()
        self.assertNotIn("/qemu/9001/status/shutdown", self.calls()[before:], "the running slot left alone")
        self.assertIn(f"{OTHER}, the template's node, is offline or not in the cluster", self.posts[-1][1])

    def test_same_identity_keeps_ha_and_replication_through_a_swap(self):
        self.enable("hello-same")
        self.run_it()
        self.run_it()
        st = self.node()
        self.assertEqual(st["ha"], {"vm:9003": "started"})
        self.assertEqual(len([j for j in st["repl"] if j["id"].startswith("9003-")]), 1, "no duplicate job")

    def moved_same(self, **kw):
        """hello-same made on node2, then moved by HA (moved_to / node_down)."""
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        self.enable("hello-same")
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["vms"]["9003"].update(kw)
        for j in st.get("repl", []):   # as Proxmox on a migration: the job to the new node now points back
            if j["id"].startswith("9003-") and j["target"] == kw.get("moved_to"):
                j["target"] = OTHER
        self.node(st)
        return len(self.calls())

    def test_same_identity_swaps_the_disk_where_ha_moved_the_guest(self):
        # a disk swap that named the template's node would fail for a VM HA moved
        before = self.moved_same(moved_to="node3")
        first_disk = self.vm(9003)["cfg"]["scsi0"].split(",")[0]
        rc, out = self.run_it()   # build 2: the root disk swapped on node3
        self.assertEqual(rc, 0, out)
        c = self.calls()[before:]
        self.assertIn("/nodes/node3/qemu/9003/status/shutdown", c)
        self.assertRegex(c, r"set /nodes/node3/qemu/9003/config --scsi0 \S+import-from=pvebakery:import/"
                            r"img-hello-1\.0\.0-2\.qcow2")
        self.assertNotIn(f"/nodes/{OTHER}/qemu/9003", c, "never looked for on the template's node")
        self.assertIn(f"hello-same-9003: on node3, not the template's {OTHER} (HA moved it); swapped there", out)
        g = self.vm(9003)
        self.assertEqual(g["status"], "running")
        self.assertEqual(self.node()["images_of"][g["cfg"]["scsi0"].split(",")[0]], IMG2)
        self.assertEqual([v for k, v in g["cfg"].items() if k.startswith("unused")], [first_disk], "the rollback")
        self.assertIn(f"hello-same refreshed: VM 9003 runs {IMG2}", self.posts[-1][1])
        self.assertEqual(sorted(j["target"] for j in self.node()["repl"] if j["id"].startswith("9003-")),
                         sorted([LOCAL, OTHER]), "never node3, where it runs; no duplicate job")

    def test_same_identity_follows_a_failback_after_the_swap(self):
        # HA moves the stopped VM home between the disk swap and the start
        before = self.moved_same(moved_to="node3")
        self.node(move_on_swap={"9003": OTHER})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()[before:]
        self.assertIn("set /nodes/node3/qemu/9003/config --scsi0", c, "swapped where it was")
        self.assertIn(f"/nodes/{OTHER}/qemu/9003/status/start", c, "started where HA put it")
        self.assertIn(f"hello-same-9003: HA moved it to {OTHER} (from node3) during the refresh; followed", out)
        self.assertEqual(self.vm(9003)["status"], "running")
        self.assertIn(f"hello-same refreshed: VM 9003 runs {IMG2}", self.posts[-1][1])

    def test_same_identity_follows_a_failback_as_it_starts_and_puts_back_there(self):
        # HA moves it home as it starts; the agent is found there, and a failed check puts the old disk back there too
        before = self.moved_same(moved_to="node3")
        first_disk = self.vm(9003)["cfg"]["scsi0"].split(",")[0]
        self.node(move_on_start={"9003": OTHER}, fail=["9003|mountpoint -q /srv/data"])
        self.patch("AGENT_WAIT", 6)   # one retry (5 s apart): enough to follow it
        self.run_it()
        c = self.calls()[before:]
        self.assertIn(f"/nodes/{OTHER}/qemu/9003/agent/ping", c, "the agent asked for where it runs")
        self.assertRegex(c, rf"set /nodes/{OTHER}/qemu/9003/config --scsi0 {re.escape(first_disk)}",
                         "the old disk put back where it is")
        g = self.vm(9003)
        self.assertEqual((g["cfg"]["scsi0"].split(",")[0], g["status"]), (first_disk, "running"))
        self.assertIn("guest hello-same not refreshed", self.posts[-1][1])
        self.assertNotIn("may be down", self.posts[-1][1], "the put-back worked")

    def test_same_identity_moved_to_a_node_without_the_image_isnt_stopped(self):
        before = self.moved_same(moved_to="node3")
        self.node(avail={"node3": 0})   # build 2 can't be cached on node3
        self.run_it()
        c = self.calls()[before:]
        self.assertNotRegex(c, r"qemu/9003/status/(shutdown|stop)|qemu/9003/config --scsi0", "left running as it is")
        self.assertTrue(any(f"{IMG2} isn't in pvebakery:import on node3, where VM 9003 is now"
                            in p[1] for p in self.posts), self.posts)
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)

    def test_same_identity_moved_checks_only_the_copy_it_uses(self):
        # a bad copy on the template's node doesn't refuse a swap that uses node3's
        before = self.moved_same(moved_to="node3")
        check, checked = pk.check_image, []

        def refuse_on_template_node(node, image):
            checked.append(node)
            if node == OTHER:
                raise pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")
            return check(node, image)
        self.patch("check_image", refuse_on_template_node)
        rc, out = self.run_it()   # build 2: swapped on node3
        self.assertEqual(rc, 0, out)
        self.assertEqual(checked, ["node3"], "only where it runs")
        self.assertIn("set /nodes/node3/qemu/9003/config --scsi0", self.calls()[before:])
        self.assertIn(f"hello-same refreshed: VM 9003 runs {IMG2}", self.posts[-1][1])
        self.assertNotIn("hello-same", self.holds())

    def test_same_identity_first_creation_refused_on_the_template_nodes_copy_is_held(self):
        # the check where it's made comes before the secrets and anything made, as its own step: held
        self.run_it()   # image 1 built and on every node; no template enabled yet
        checked = []

        def refuse(node, image):
            checked.append((node, image))
            raise pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")
        self.patch("check_image", refuse)
        self.enable("hello-same")
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertEqual(checked, [(OTHER, IMG1)], "where it's made")
        self.assertNotIn("9003", self.node().get("vms", {}), "nothing made")
        self.assertEqual(self.holds()["hello-same"]["step"], "image check")

    def test_same_identity_whose_node_is_offline_isnt_touched(self):
        before = self.moved_same(node_down=True)   # its node offline: /cluster/resources says "unknown"
        self.run_it()
        c = self.calls()[before:]
        self.assertNotRegex(c, r"qemu/9003/status/(shutdown|stop)|qemu/9003/config --scsi0",
                            "nothing stopped or swapped")
        self.assertTrue(any("VM 9003's node is offline; not touching it" in p[1] for p in self.posts), self.posts)
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)

    # ---- a persistent GitHub runner's guest (as runner-persistent's githubRunner), on hello-same's images
    TOKEN = "registration-token-never-shown"
    REGISTER = ["/usr/local/sbin/runner-register", "https://github.com/example-org", "self-hosted"]

    def runner(self, status="online busy=false"):
        """hello-same as a runner's template: replaces CT 9030, registered through a stub App helper, in the HA rule
        node2-first."""
        lib = os.path.join(self.d, "runner-lib")
        os.makedirs(os.path.join(lib, "github-app"), exist_ok=True)
        with open(os.path.join(lib, "github-app", "github-app.sh"), "w", encoding="utf-8") as f:
            f.write('echo "$*" >> "$STUBPVE/gh-calls"\n'
                    f'case $1 in registration-token) echo {self.TOKEN} ;; '
                    'status) cat "$STUBPVE/gh-status" ;; *) exit 2 ;; esac\n')
        self.gh(status)
        self.patch("RUNNER_LIB", lib)
        self.patch("ONLINE_WAIT", 0)
        self.patch("ONLINE_TRIES", 2)
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"].update(
            replaces="ct:9030", haRule="node2-first", githubRunner={"app": "github-app", "register": self.REGISTER})
        self.node(rules={"node2-first": {"rule": "node2-first", "type": "node-affinity",
                                         "resources": "ct:9030,vm:9020", "nodes": "node2:2,node4:1,node3:1",
                                         "digest": "d1"}})

    def gh(self, status):
        with open(os.path.join(self.d, "gh-status"), "w", encoding="utf-8") as f:
            f.write(status + "\n")

    def gh_calls(self):
        try:
            with open(os.path.join(self.d, "gh-calls"), encoding="utf-8") as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def ct_replaced(self, status, ha=None):
        st = self.node()
        st["others"] = [{"type": "lxc", "vmid": 9030, "node": OTHER, "tags": "", "name": "old-runner",
                         "status": status}]
        if ha:
            st.setdefault("ha", {})["ct:9030"] = ha
        self.node(st)

    def test_a_runner_guest_is_registered_over_the_agent_and_joins_its_ha_rule(self):
        self.runner()
        self.ct_replaced("stopped", ha="stopped")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.vm(9003)["status"], "running")
        st = self.node()
        (p,) = st["piped"]
        self.assertEqual((p["vmid"], p["argv"]), ("9003", self.REGISTER))
        self.assertEqual(p["stdin"], self.TOKEN + "\n", "the token only on the register command's stdin")
        self.assertNotIn(self.TOKEN, self.calls(), "never an argument")
        self.assertNotIn(self.TOKEN, out + "".join(t for _, t in self.posts), "nor a log line or a post")
        self.assertEqual(self.gh_calls(), ["registration-token", "status"], "registered, then seen online")
        self.assertEqual(st["rules"]["node2-first"]["resources"], "ct:9030,vm:9020,vm:9003", "with the rule's digest")
        self.assertEqual(st["ha"]["vm:9003"], "started")
        self.assertIn("hello-same created: VM 9003", self.posts[-1][1])
        c = self.calls().splitlines()
        reg = next(i for i, x in enumerate(c) if "guest exec 9003" in x and "runner-register" in x)
        check = next(i for i, x in enumerate(c) if "agent/exec" in x and i > reg)
        self.assertLess(reg, check, "registered before the health check, which wants the runner running")
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)   # up to date: in the rule once, not registered again
        self.assertEqual(self.node()["rules"]["node2-first"]["resources"], "ct:9030,vm:9020,vm:9003")
        self.assertEqual(len(self.node()["piped"]), 1)

    def test_a_registration_whose_status_poll_is_refused_isnt_run_again(self):
        """`qm guest exec` starts the register command, then a freeze refuses its own status poll. It ran, so a retry
        would run a second one beside it (the token again)."""
        self.runner()
        self.node(refuse={"9003": {"qm-register-status": 1}})
        rc, out = self.run_it()
        self.assertEqual(len(self.node()["piped"]), 1, "the register command started once")
        self.assertEqual(self.node()["refused"], ["9003 qm-register-status"])
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn(f"hello-same-9003 on {OTHER}: registration failed (CalledProcessError, its status poll "
                      "refused: it may have run)", alert)
        self.assertNotIn(self.TOKEN, out + alert)

    def test_a_registration_whose_start_is_refused_runs_once_it_thaws(self):
        self.runner()
        self.node(refuse={"9003": {"guest-exec": 2}})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.node()["piped"]), 1)
        self.assertEqual(self.node()["refused"], ["9003 guest-exec", "9003 guest-exec"])

    def test_a_runner_guest_waits_while_the_guest_it_replaces_runs(self):
        self.runner()
        self.ct_replaced("running", ha="started")
        self.run_it()
        self.assertIsNone(self.vm(9003), "two guests never hold one MAC")
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello-same not refreshed (replaces): VM 9003 not started: ct:9030 is running: stop it "
                      "through HA first", alert)
        self.ct_replaced("stopped", ha="started")   # stopped by hand, but HA would start it again
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 1)
        self.assertIsNone(self.vm(9003))
        self.assertIn("HA still wants ct:9030 started", [t for a, t in self.posts if a][-1])
        self.ct_replaced("stopped", ha="stopped")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(self.vm(9003)["status"], "running")

    def test_a_runner_guest_github_doesnt_see_online_is_removed(self):
        self.runner(status="offline busy=false")
        self.run_it()
        self.assertIsNone(self.vm(9003), "a first creation that didn't finish is removed")
        self.assertIn("GitHub sees the runner as 'offline busy=false'", [t for a, t in self.posts if a][-1])

    def test_a_failed_registration_fails_the_launch_without_the_token(self):
        self.runner()
        self.node(pipe_exit=1)
        rc, out = self.run_it()
        self.assertIsNone(self.vm(9003))
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("(create): register: hello-same-9003: registration exit 1: register: a job is running", alert)
        self.assertNotIn(self.TOKEN, out + alert)

    def test_a_runner_guest_isnt_swapped_during_a_job(self):
        self.runner()
        self.run_it()   # VM 9003 on image 1
        self.gh("online busy=true")
        before = self.calls()
        self.run_it()   # image 2: the runner is on a job
        self.assertEqual(self.vm(9003)["image"], IMG1)
        self.assertNotIn("qemu/9003/status/shutdown", self.calls()[len(before):], "never stopped mid-job")
        self.gh("online busy=false")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertIn(f"hello-same refreshed: VM 9003 runs {IMG2}", self.posts[-1][1])
        self.assertEqual(len(self.node()["piped"]), 2, "the new root disk registered again")

    def test_a_forced_swap_of_a_busy_runner_says_to_ask_again(self):
        # onto the same image, nothing retries it by itself
        self.runner()
        self.run_it()
        self.tree["launch-templates"]["hello-same"].update(memoryMiB=2048)
        self.gh("online busy=true")
        out = io.StringIO()
        with redirect_stdout(out):
            pk.refresh_all(self.tree, NOW, ("hello-same",), force=True)
        self.assertIn("hello-same: not refreshed now, the runner is online busy=true; nothing retries a swap onto the "
                      "same image by itself: `pvebakery refresh hello-same` again once it's idle", out.getvalue())
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "1024")

    def test_a_cut_off_swap_found_on_its_old_disk_registers_a_runner_github_doesnt_see_online(self):
        # killed between restore_identity's scsi0 and put_back's registration: the new disk's --replace voided the
        # old disk's credentials, though the old disk is in place
        self.runner()
        self.run_it()   # VM 9003 on image 1, registered once
        st = self.guests()
        st["hello-same"]["swap"] = {"disk": self.vm(9003)["cfg"]["scsi0"].split(",")[0],
                                    "image": IMG2, "at": "2026-10-17T11:00Z", "unused": []}
        pk.write_json(pk.guests_path(), st)
        marked = dict(st)
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW, ("hello-same",))
        self.assertEqual(len(self.node()["piped"]), 1, "GitHub sees it online: left alone")
        pk.write_json(pk.guests_path(), marked)
        self.gh("offline busy=false")
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW, ("hello-same",))
        self.assertEqual(len(self.node()["piped"]), 2, "offline: registered again")

    def test_a_failed_swap_registers_the_restored_disk_again(self):
        self.runner()
        self.run_it()   # VM 9003 on image 1, registered once
        self.node(fail=["mountpoint -q /srv/data"])   # image 2's health check fails after its registration
        self.run_it()
        self.assertEqual(self.vm(9003)["status"], "running", "the old disk back and running")
        piped = self.node()["piped"]
        self.assertEqual(len(piped), 3, "image 1, image 2, then image 1's disk again: --replace voided its credentials")
        self.assertIn("guest hello-same not refreshed (health check)", [t for a, t in self.posts if a][-1])

    def test_an_up_to_date_runner_github_forgot_is_registered_again(self):
        self.runner()
        self.run_it()
        self.gh("absent")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0)
        self.assertEqual(len(self.node()["piped"]), 2)
        self.gh("offline busy=false")   # known to GitHub: left alone
        with redirect_stdout(io.StringIO()):
            pk.refresh_all(self.tree, NOW)
        self.assertEqual(len(self.node()["piped"]), 2)

    def test_ha_needs_replicate(self):
        tc = bakery.TreeCase()
        tc.setUp()
        self.addCleanup(tc.doCleanups)
        tc.edit(os.path.join("launch-templates", "hello.yml"), lambda doc: doc.update(ha=True, replicate=False))
        with self.assertRaises(pk.Invalid) as cm:
            pk.check_all(tc.root)
        self.assertIn("ha needs replicate", str(cm.exception))

    def test_a_failed_health_check_leaves_the_running_guest_alone(self):
        self.enable("hello")
        self.run_it()
        self.node(fail=["9002|systemctl is-active -q hello.service"])
        self.run_it()
        self.assertEqual(self.vm(9001)["status"], "running", "the old guest never stopped")
        self.assertIsNone(self.vm(9002), "the failed slot is destroyed")
        self.assertTrue(self.posts[-1][0])
        self.assertIn("guest hello not refreshed (health check)", self.posts[-1][1])
        self.assertEqual(self.guests()["hello"]["active"], 9001)

    def test_a_running_slot_is_never_taken_as_idle(self):
        self.enable("hello")
        self.run_it()   # 9001 runs
        os.remove(pk.GUESTS)   # state lost
        self.run_it()
        self.assertEqual(self.vm(9001)["status"], "stopped")
        self.assertEqual(self.vm(9002)["status"], "running", "the new image went into the idle slot, 9002")

    # ---- the recorded active slot found stopped (HA in error, an operator's stop): no slot runs
    def active_stopped(self, builds):
        """hello built <builds> times, in an HA rule, then its active slot stopped behind pvebakery's back: HA, onboot
        and replication still its own."""
        self.enable("hello")
        self.in_rule()
        for _ in range(builds):
            self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["vms"][str(self.guests()["hello"]["active"])]["status"] = "stopped"
        self.node(st)

    def assert_stopped_active_retired(self, old, new, old_image, new_image):
        self.assertEqual((self.vm(new)["status"], self.vm(new)["image"]), ("running", new_image))
        self.assertIsNotNone(self.vm(old), "never taken as idle")
        self.assertEqual((self.vm(old)["status"], self.vm(old)["image"]), ("stopped", old_image), "the rollback")
        self.assertEqual(self.vm(old)["cfg"].get("onboot"), "0", "not started at boot beside the new one")
        st = self.node()
        self.assertEqual(st["ha"], {f"vm:{new}": "started"}, "nor by HA")
        self.assertFalse([j for j in st["repl"] if j["id"].startswith(f"{old}-")], "its replicas gone")
        self.assertEqual(self.rule_members(), f"ct:9012,vm:9031,vm:{new}")
        row = self.guests()["hello"]
        self.assertEqual((row["active"], row["previous"]), (new, {"vmid": old, "image": old_image}))
        post = self.posts[-1][1]
        self.assertIn(f"hello refreshed: VM {new} runs {new_image}; VM {old} ({old_image}) was already stopped, kept "
                      "for rollback", post)
        self.assertNotIn("no downtime", post, "no slot ran")

    def test_a_stopped_active_slot_b_is_retired_once_the_new_one_runs(self):
        self.active_stopped(2)   # 9002 active on image 2, 9001 its rollback
        self.assertEqual(self.run_it()[0], 0)
        self.assert_stopped_active_retired(9002, 9001, IMG2, "img-hello-1.0.0-3.qcow2")

    def test_a_stopped_active_slot_a_is_kept_and_the_older_slot_destroyed(self):
        self.active_stopped(3)   # 9001 active on image 3, 9002 its rollback on image 2
        self.assertEqual(self.run_it()[0], 0)
        self.assert_stopped_active_retired(9001, 9002, "img-hello-1.0.0-3.qcow2", "img-hello-1.0.0-4.qcow2")

    def test_a_new_slot_that_fails_beside_a_stopped_active_one_says_so_and_isnt_held(self):
        self.active_stopped(1)
        self.node(fail=["9002|systemctl is-active -q hello.service"])
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (create): health check: ", alert)
        self.assertIn("VM 9001, the active slot, was already stopped and is left as it was: the half-made VM 9002 is "
                      "removed, and the next refresh makes it again", alert)
        self.assertNotIn("still runs", alert, "no slot does")
        self.assertNotIn("Nothing ran before it", alert)
        self.assertNotIn("hello", self.holds(), "nothing runs, so the next refresh tries again")
        self.assertIsNone(self.vm(9002))
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["image"]), ("stopped", IMG1), "not started either")
        self.assertEqual(self.node()["ha"], {"vm:9001": "started"})
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.node(fail=[])
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assert_stopped_active_retired(9001, 9002, IMG1, IMG2)

    def test_a_new_slot_that_fails_after_ha_started_the_active_one_again_is_held_as_usual(self):
        self.active_stopped(1)
        self.node(fail=["9002|systemctl is-active -q hello.service"])
        real = pk.Guest.start

        def start(g):   # the new slot's start: HA starts 9001 meanwhile
            st = self.node()
            st["vms"]["9001"]["status"] = "running"
            self.node(st)
            return real(g)
        self.patch("Guest", type("G", (pk.Guest,), {"start": start}))
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (health check): ", alert)
        self.assertIn("The guest that ran before still runs.", alert)
        self.assertNotIn("already stopped", alert)
        self.assertEqual(self.holds()["hello"]["step"], "health check")
        self.assertEqual(self.vm(9001)["status"], "running")
        self.assertIsNone(self.vm(9002))

    def test_a_refusal_beside_a_stopped_active_slot_doesnt_say_it_runs(self):
        self.active_stopped(1)
        self.tree["launch-templates"]["hello"]["node"] = "node9"   # not in the cluster: refused, nothing changed
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (node): node9, the template's node, is offline", alert)
        self.assertTrue(alert.endswith("The guest that ran before, VM 9001, is stopped."), alert)
        self.assertEqual(self.vm(9001)["status"], "stopped")

    def test_a_first_launch_refused_claims_no_guest(self):
        self.enable("hello")
        self.tree["launch-templates"]["hello"]["node"] = "node9"
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (node)", alert)
        self.assertNotIn("The guest that ran before", alert)

    def test_a_failed_retire_of_a_stopped_active_slot_says_it_may_start_again(self):
        self.active_stopped(1)
        real = pk.Guest.retire

        def retire(g):
            if g.vmid == 9001:
                raise OSError("no quorum")
            return real(g)
        self.patch("Guest", type("G", (pk.Guest,), {"retire": retire}))
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("retiring VM 9001 failed (OSError), so it may start again, though it was already stopped. Stop "
                      "it: ", alert)
        self.assertNotIn("still be running", alert)

    def test_a_state_file_not_written_beside_a_stopped_active_slot_doesnt_say_it_runs(self):
        self.active_stopped(1)
        real = pk.write_json

        def write_json(path, data):
            if path == pk.guests_path():
                raise OSError(30, "Read-only file system")
            return real(path, data)
        self.patch("write_json", write_json)
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (state): VM 9002 runs", alert)
        self.assertIn("; VM 9001 was already stopped but wasn't retired, so it may start again", alert)
        self.assertNotIn("still runs", alert)

    def test_same_identity_keeps_its_data_volume_and_one_previous_disk(self):
        self.enable("hello-same")
        self.assertEqual(self.run_it()[0], 0)
        g = self.vm(9003)
        self.assertEqual(g["status"], "running")
        self.assertIn("scsi1", g["cfg"], "data volume")
        self.assertIn(f"virtio={MAC},bridge=vmbr0", g["net0"])
        mount = next(sc for n, sc in self.node()["scripts"] if "mkfs.ext4 -q -L pvebakery-data" in sc)
        self.assertIn("if [ $rc -eq 2 ]; then mkfs.ext4", mount, "formats only a blank volume")
        self.assertIn("not formatting", mount, "any other blkid failure stops")
        first_disk = g["cfg"]["scsi0"].split(",")[0]
        self.run_it()   # build 2: the root disk swapped, the same VM, MAC and data volume
        g = self.vm(9003)
        self.assertEqual(g["status"], "running")
        self.assertEqual(self.node()["images_of"][g["cfg"]["scsi0"].split(",")[0]], IMG2)
        self.assertEqual([v for k, v in g["cfg"].items() if k.startswith("unused")], [first_disk], "the rollback")
        self.assertIn("scsi1", g["cfg"])
        self.assertRegex(self.posts[-1][1], rf"hello-same refreshed: VM 9003 runs {re.escape(IMG2)} "
                                            rf"\(was {re.escape(IMG1)}\), \d+ s down")
        self.run_it()   # build 3: still only one previous disk
        g = self.vm(9003)
        self.assertEqual(len([k for k in g["cfg"] if k.startswith("unused")]), 1)

    def test_a_failed_first_creation_is_removed_so_the_next_is_whole(self):
        self.enable("hello-same")
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.run_it()
        self.assertIsNone(self.vm(9003), "nothing half-made left")
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello-same not refreshed (create): ", alert)   # there was no guest before
        self.assertIn("Nothing ran before it: the half-made VM 9003 is removed, and the next refresh makes it again",
                      alert)
        self.assertNotIn("The guest that ran before still runs", alert)
        self.node(fail=[])
        out = io.StringIO()
        with redirect_stdout(out):   # a first creation is never held
            self.assertEqual(pk.refresh_all(self.tree, NOW), 0, out.getvalue())
        self.assertIn("scsi1", self.vm(9003)["cfg"], "created whole, with its data volume")

    def test_only_a_first_slot_that_fails_says_nothing_ran_before(self):
        # the ❌'s ending is true in both cases
        self.enable("hello")
        self.node(import_fail_create=True)
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed (create): ", alert)
        self.assertIn("Nothing ran before it: the half-made VM 9001 is removed", alert)
        self.assertNotIn("The guest that ran before still runs", alert)
        self.node(import_fail_create=False)
        self.assertEqual(self.run_it()[0], 0)   # VM 9001 runs build 2
        self.node(import_fail_create=True)
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello not refreshed: CalledProcessError: import timed out", alert)
        self.assertNotIn("Nothing ran before", alert, "VM 9001 ran before, and still runs")
        self.assertEqual(self.vm(9001)["status"], "running")

    def test_an_unexpected_error_is_that_guests_x_and_the_next_guest_still_refreshes(self):
        # an unexpected error must not escape refresh_all and skip every later guest
        self.enable("hello", "hello-same")
        real = pk.refresh

        def refresh(tree, name, now, log, force=False, rotate=False, skip_idle=False):
            if name == "hello":
                raise TypeError("'NoneType' object is not subscriptable")
            return real(tree, name, now, log)
        with mock.patch.object(pk, "refresh", refresh):
            self.run_it()
        self.assertTrue(any(a and "guest hello not refreshed: TypeError: 'NoneType' object is not subscriptable" in t
                            for a, t in self.posts), self.posts)
        self.assertEqual(self.vm(9003)["status"], "running", "hello-same, after it, still refreshed")

    def test_same_identity_puts_the_old_disk_back_when_the_new_one_fails(self):
        self.enable("hello-same")
        self.run_it()
        first_disk = self.vm(9003)["cfg"]["scsi0"].split(",")[0]
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.run_it()
        g = self.vm(9003)
        self.assertEqual(g["cfg"]["scsi0"].split(",")[0], first_disk, "old root disk back")
        self.assertEqual(g["status"], "running")
        self.assertFalse([k for k in g["cfg"] if k.startswith("unused")], "the failed new disk deleted")
        self.assertIn("guest hello-same not refreshed", self.posts[-1][1])

    # ---- a refresh that keeps failing in the new guest is held
    def test_a_swap_that_fails_its_check_is_held_until_the_image_or_template_changes(self):
        self.enable("hello-same")
        self.run_it()
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.run_it()   # image 2: data volume fails, the old disk back
        self.assertIn(f"Held: not tried again on {IMG2} until it or the launch template changes "
                      "(`pvebakery refresh hello-same` tries it now).", self.posts[-1][1])
        h = self.holds()["hello-same"]
        self.assertEqual((h["image"], h["step"]), (IMG2, "health check"))
        posts, before = len(self.posts), len(self.calls())
        for _ in range(2):   # two applies the same day
            fails, out = self.refresh_now()
            self.assertEqual(fails, 0, out)
            self.assertIn("refresh hello-same: held since", out)
        self.assertNotIn("qemu/9003/status/shutdown", self.calls()[before:], "not stopped again")
        warned = [t for a, t in self.posts[posts:] if a]
        self.assertEqual(len(warned), 1, "one ⚠️ a day")
        self.assertIn(f":warning: guest hello-same: its refresh to {IMG2} failed at health check", warned[0])
        before = len(self.calls())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.refresh_all(self.tree, NOW, ("hello-same",), force=True), 1)   # asked for by name
        self.assertIn("qemu/9003/status/shutdown", self.calls()[before:], "tried again")
        self.node(fail=[])
        self.tree["launch-templates"]["hello-same"]["memoryMiB"] += 512   # a change to the template
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertIn("refresh hello-same: its hold ended", out)
        self.assertNotIn("hello-same", self.holds())
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2)

    def test_a_first_creation_that_fails_isnt_held(self):
        # nothing runs, so nothing is stopped again: the next apply makes it, as before
        self.enable("hello-same")
        self.node(fail=["9003|mountpoint -q /srv/data"])
        self.run_it()
        self.assertNotIn("hello-same", self.holds())
        self.assertNotIn("Held:", [t for a, t in self.posts if a][-1])

    def test_a_hold_ends_only_with_a_refresh_that_did_something(self):
        # a busy runner's refresh returns None without trying the image: the hold stays
        self.enable("hello-same")
        lt = self.tree["launch-templates"]["hello-same"]
        log = pk.RunLog(lambda _: None)
        self.assertTrue(pk.set_hold(self.tree, "hello-same", lt, "health check", NOW, log))
        with mock.patch.object(pk, "refresh", return_value=None):
            pk.refresh_one(self.tree, "hello-same", lt, NOW, log)
        self.assertIn("hello-same", self.holds())
        with mock.patch.object(pk, "refresh", return_value="hello-same refreshed: …"):
            pk.refresh_one(self.tree, "hello-same", lt, NOW, log)
        self.assertNotIn("hello-same", self.holds())

    def test_a_hold_left_behind_by_a_refresh_that_worked_holds_nothing(self):
        # clear_hold couldn't write after a good refresh: the up-to-date pass still runs, no false ⚠️
        self.enable("hello-same")
        self.run_it()
        lt = self.tree["launch-templates"]["hello-same"]
        log = pk.RunLog(lambda _: None)
        self.assertTrue(pk.set_hold(self.tree, "hello-same", lt, "health check", NOW, log))
        self.assertEqual(self.holds()["hello-same"]["image"], self.guests()["hello-same"]["image"])
        self.assertIsNone(pk.held(self.tree, "hello-same", lt))
        posts = len(self.posts)
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertNotIn("held since", out)
        self.assertEqual([t for a, t in self.posts[posts:] if a], [])

    def test_a_hold_follows_the_launch_hook_script_too(self):
        lt = dict(self.tree["launch-templates"]["hello-ct"], launchHook="h")
        root = os.path.join(self.d, "tree")
        hooks = os.path.join(root, "launch-hooks")
        os.makedirs(hooks)
        self.patch("TREE", root)   # launch hooks come from <tree>/launch-hooks
        with open(os.path.join(hooks, "h.sh"), "w", encoding="utf-8") as f:
            f.write("exit 1\n")
        before = pk.template_hash(lt)
        with open(os.path.join(hooks, "h.sh"), "w", encoding="utf-8") as f:
            f.write("exit 0\n")   # a change fixes only the hook
        self.assertNotEqual(pk.template_hash(lt), before)

    def test_a_failure_outside_the_guest_isnt_held(self):
        self.enable("hello-same")
        self.run_it()
        self.node(avail={OTHER: 0})   # build 2 can't be cached: step image
        self.run_it()
        self.assertNotIn("hello-same", self.holds())
        self.assertNotIn("Held:", [t for a, t in self.posts if a][-1])

    def test_an_unreadable_holds_file_holds_nothing(self):
        self.enable("hello-same")
        self.run_it()
        with open(pk.holds_path(), "w", encoding="utf-8") as f:
            f.write("{")   # cut short
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
        self.run_it()   # image 2; then pinned back: the refresh still runs
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertNotIn("held since", out)
        log = pk.RunLog(lambda _: None)
        self.assertTrue(pk.set_hold(self.tree, "hello-same", self.tree["launch-templates"]["hello-same"],
                                    "health check", NOW, log), "an unreadable file is replaced")
        self.assertEqual(self.holds()["hello-same"]["step"], "health check")

    # ---- an image goes into a guest only as the file its manifest records
    def test_an_image_that_isnt_its_manifests_file_is_refused(self):
        self.run_it()   # image 1 built and on every node; no template enabled yet
        with open(os.path.join(self.d, "nodes", OTHER, "import", IMG1), "ab") as f:
            f.write(b"planted")
        self.enable("hello-same")
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertIn(f"{IMG1} on {OTHER}: sha512", self.posts[-1][1])
        self.assertIn("isn't its manifest's", self.posts[-1][1])
        self.assertNotIn("9003", self.node().get("vms", {}), "no guest made from it")

    def test_a_refused_image_leaves_a_same_identity_guest_running_with_no_swap_marker_and_holds(self):
        self.enable("hello-same")
        self.run_it()
        self.run_it()   # 9003 on image 2
        disk = self.disk_of()
        with open(os.path.join(self.d, "nodes", OTHER, "import", IMG1), "ab") as f:
            f.write(b"planted")
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1   # back to image 1, which isn't its file now
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertIn("isn't its manifest's", self.posts[-1][1])
        self.assertEqual((self.vm(9003)["status"], self.disk_of()), ("running", disk), "never stopped, its disk kept")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2)
        self.assertNotIn("swap", self.guests()["hello-same"], "no marker: the next run doesn't resume a swap")
        self.assertEqual(self.holds()["hello-same"]["step"], "image check", "held: a planted file doesn't mend itself")

    def test_the_image_is_checked_where_the_guest_runs_before_the_marker(self):
        """A swap's one check (the node the guest runs on now, which HA may have changed) comes before the swap marker
        and the stop: refused there, the guest is untouched and nothing is left to resume."""
        self.enable("hello-same")
        self.run_it()
        self.run_it()   # 9003 on image 2
        disk, calls = self.disk_of(), []
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1

        def check(node, image):
            calls.append(node)
            raise pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")
        self.patch("check_image", check)
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertEqual(calls, [OTHER], "checked once, where the guest runs")
        self.assertEqual((self.vm(9003)["status"], self.disk_of()), ("running", disk))
        self.assertNotIn("swap", self.guests()["hello-same"])

    def test_a_file_that_cant_be_read_retries_and_one_that_differs_holds(self):
        """A hash that can't be read now (SSH, a timeout) is step `image`, retried; a hash that differs is
        `image check`, held. Mixed up, a network blip would hold a guest until someone noticed."""
        def failing(exc):
            def verify(node, name):
                raise exc
            return verify
        for exc, step in ((pk.Unreadable("x on node2: can't read it to check (TimeoutExpired)"), "image"),
                          (RuntimeError("x on node2: sha512 … isn't its manifest's …"), "image check")):
            with self.subTest(step=step), mock.patch.object(pk, "verify_image", failing(exc)):
                with self.assertRaises(pk.BuildFailed) as cm:
                    pk.check_image("node2", "x")
                self.assertEqual(cm.exception.step, step)
                self.assertEqual(step in pk.HOLD_STEPS, step == "image check")

    def test_a_pin_with_no_manifest_is_refused(self):
        self.run_it()
        planted = "img-hello-1.0.0-9.qcow2"   # its recipe version is there (the disk size), its build never was
        with open(os.path.join(self.d, "nodes", OTHER, "import", planted), "wb") as f:
            f.write(b"not ours")
        self.enable("hello-same")
        self.tree["launch-templates"]["hello-same"]["pin"] = planted
        fails, out = self.refresh_now()
        self.assertEqual(fails, 1, out)
        self.assertIn(f"{planted}: no manifest of a published image records its sha512", self.posts[-1][1])
        self.assertNotIn("9003", self.node().get("vms", {}))

    # ---- a same-identity swap cut off: killed mid-swap, put back by the next run
    def swapped_twice(self):
        """hello-same made on image 1, swapped to image 2, then pinned back to 1: the next refresh_all is a swap."""
        self.enable("hello-same")
        self.run_it()
        self.run_it()
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
        return self.vm(9003)["cfg"]["scsi0"].split(",")[0]   # image 2's disk: the one that must run after a cut-off

    def disk_of(self, v=9003):
        return self.vm(v)["cfg"]["scsi0"].split(",")[0]

    def killed_at(self, at=lambda argv, data: False, on_write=lambda state: False, sigterm=False):
        """refresh_all in a forked child that dies like SIGKILL (os._exit: no except, no finally) just before the
        first call <at>(argv, stdin) matches, or before guests.json is written with <on_write>(state) true."""
        pid = os.fork()
        if pid == 0:   # the child: never returns into the test runner
            try:
                real_run, real_write = pk.subprocess.run, pk.write_json

                def run(argv, *a, **kw):
                    data = kw.get("input") or ""
                    if at(" ".join(map(str, argv)), data if isinstance(data, str) else data.decode("utf-8", "replace")):
                        os._exit(137)
                    return real_run(argv, *a, **kw)

                def write(path, state):
                    if path == pk.guests_path() and on_write(state):
                        os._exit(137)
                    return real_write(path, state)
                pk.subprocess.run = run
                real_capped = pk.run_capped

                def capped(argv, input, timeout, limit=pk.OUTPUT_MAX):   # pct exec's output, bounded: same kill point
                    if at(" ".join(map(str, argv)), input or ""):
                        os._exit(137)
                    return real_capped(argv, input, timeout, limit)
                pk.run_capped = capped
                pk.write_json = write
                if sigterm:
                    signal.signal(signal.SIGTERM, pk.stopped)
                with redirect_stdout(io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()):
                    pk.refresh_all(self.tree, NOW)
            except BaseException:   # noqa: BLE001 (the child ends below whatever happened)
                pass
            os._exit(0)   # the run ended without reaching the kill
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 137, "killed where planted")

    def resume(self):
        """The next run after a cut-off: returns (failures, output, the calls it made)."""
        before = len(self.calls())
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW)
        return fails, out.getvalue(), self.calls()[before:]

    def assert_put_back(self, disk, fails, out, how):
        self.assertEqual(fails, 1, out)
        g = self.vm(9003)
        self.assertEqual((self.disk_of(), g["status"]), (disk, "running"), "image 2's disk back, running")
        self.assertEqual(self.node()["images_of"][disk], IMG2)
        self.assertNotIn("swap", self.guests()["hello-same"], "the marker cleared")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2, "not taken as up to date")
        self.assertIn(f"a refresh of VM 9003 onto {IMG1}", self.posts[-1][1])
        self.assertIn(how, self.posts[-1][1])
        self.assertTrue(self.posts[-1][0], "an alert")
        self.assertNotIn("The guest that ran before still runs", self.posts[-1][1])

    def assert_one_rollback_disk(self, new_disk_deleted=None):
        unused = [v for k, v in self.vm(9003)["cfg"].items() if k.startswith("unused")]
        self.assertLessEqual(len(unused), 1, unused)
        if new_disk_deleted:
            self.assertNotIn(new_disk_deleted, unused + [self.disk_of()], "the untested disk deleted")

    def test_a_swap_cut_off_puts_the_template_fields_it_set_back_too(self):
        # the swap set memory with the new disk; the marker's `config` puts it back with the old one
        disk = self.swapped_twice()
        self.tree["launch-templates"]["hello-same"]["memoryMiB"] = 2048
        self.killed_at(at=lambda argv, data: "qemu/9003/status/start" in argv)
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "2048", "set with the new disk before the kill")
        self.assertEqual(self.guests()["hello-same"]["swap"]["config"], {"memory": "1024"})
        fails, out, _ = self.resume()
        self.assertEqual(self.vm(9003)["cfg"]["memory"], "1024")
        self.assert_put_back(disk, fails, out, "the new disk")
        self.assertIn("the next refresh tries the new image again", self.posts[-1][1])

    def test_killed_before_the_stop_leaves_it_running_untouched(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: "qemu/9003/status/shutdown" in argv)
        self.assertEqual(self.guests()["hello-same"]["swap"]["disk"], disk, "the marker, written before the stop")
        fails, out, c = self.resume()
        self.assertNotIn("qemu/9003/status/shutdown", c, "running on its own disk: not stopped again")
        self.assertNotIn("import-from", c, "never swapped again in the same run")
        self.assert_put_back(disk, fails, out, f"{disk} was still in place")

    def test_killed_after_the_stop_is_started_again_on_its_own_disk(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: "import-from" in argv)
        self.assertEqual(self.vm(9003)["status"], "stopped")
        fails, out, c = self.resume()
        self.assertNotIn("import-from", c)
        self.assert_put_back(disk, fails, out, "(stopped): started again")

    def test_killed_after_the_import_puts_the_old_disk_back(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: "qemu/9003/status/start" in argv)
        new = self.disk_of()
        self.assertNotEqual(new, disk, "the untested disk is scsi0, the good one an unusedN")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG2)
        fails, out, c = self.resume()
        self.assertNotIn("import-from", c)
        self.assert_put_back(disk, fails, out, f"the new disk {new} was in, so {disk} is back")
        self.assert_one_rollback_disk(new)

    def test_killed_during_the_health_check_puts_the_old_disk_back(self):
        disk = self.swapped_twice()
        self.killed_at(at=lambda argv, data: "mountpoint -q /srv/data" in argv + data and "9003" in argv)
        new = self.disk_of()
        self.assertEqual(self.vm(9003)["status"], "running", "up on the untested disk")
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, f"{disk} is back and {new} deleted")
        self.assert_one_rollback_disk(new)

    def test_killed_after_the_check_before_the_record_puts_the_old_disk_back(self):
        disk = self.swapped_twice()
        self.killed_at(on_write=lambda st: "swap" not in st.get("hello-same", {"swap": 1}))
        self.assertIn("swap", self.guests()["hello-same"], "nothing recorded the success")
        fails, out, _ = self.resume()
        self.assert_put_back(disk, fails, out, "is back")
