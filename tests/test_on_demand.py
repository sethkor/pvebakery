"""onDemand launch templates: a same-identity VM kept off between uses, made, swapped and started only by a refresh
asked for by name (always onto a fresh root disk), never by the scheduled run, a build or the up-to-date pass, and
never started at boot. The schema's checks of the key are here too.

hello-same is VM 9003 on node2 (RefreshBase moves it there); this node is node1."""
import io
import os
from contextlib import redirect_stdout

import bakery
from bakery import NOW, pk

SAME = 9003   # hello-same's VM
IMG1, IMG2 = "img-hello-1.0.0-1.qcow2", "img-hello-1.0.0-2.qcow2"
LEFT = "hello-same: on demand: left alone by the scheduled run and builds"


class OnDemand(bakery.RefreshBase):

    def setUp(self):
        super().setUp()
        self.tree["launch-templates"]["hello-same"].update(onDemand=True, ha=False, replicate=False)
        self.enable("hello-same")

    def by_name(self, rc=0):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW, ("hello-same",), force=True), rc, out.getvalue())
        return out.getvalue()

    def scheduled(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW, rotate=True), 0, out.getvalue())
        return out.getvalue()

    def stop(self):
        st = self.node()
        st["vms"][str(SAME)]["status"] = "stopped"
        self.node(st)

    def made(self):
        """Built once (the build leaves it alone), then made by a refresh by name."""
        self.assertEqual(self.run_it()[0], 0)
        self.by_name()
        self.assertEqual((self.vm(SAME)["status"], self.guests()["hello-same"]["image"]), ("running", IMG1))

    def test_a_build_and_the_scheduled_run_dont_make_it(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn(LEFT, out)
        self.assertIsNone(self.vm(SAME))
        self.assertIn(LEFT, self.scheduled())
        self.assertIsNone(self.vm(SAME), "nor the scheduled run")

    def test_a_refresh_by_name_makes_it_running_but_not_started_at_boot(self):
        self.made()
        self.assertEqual(self.vm(SAME)["cfg"]["onboot"], "0")
        self.assertNotIn(f"qemu/{SAME}/config --onboot 1", self.calls())
        self.assertIn(f"hello-same created: VM {SAME} runs {IMG1}", self.posts[-1][1])

    def test_a_refresh_by_name_swaps_a_stopped_guest_onto_a_fresh_disk_of_the_same_image(self):
        self.made()
        first = self.vm(SAME)["cfg"]["scsi0"].split(",")[0]
        self.stop()
        before = len(self.calls())
        self.by_name()
        c = self.calls()[before:]
        self.assertRegex(c, rf"qemu/{SAME}/config --scsi0 \S+import-from=pvebakery:import/{IMG1}",
                         "the same image, a fresh disk")
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", c, "already stopped")
        self.assertIn(f"qemu/{SAME}/status/start", c)
        vm = self.vm(SAME)
        self.assertEqual((vm["status"], self.guests()["hello-same"]["image"]), ("running", IMG1))
        self.assertNotEqual(vm["cfg"]["scsi0"].split(",")[0], first)
        self.assertIn(first, [v for k, v in vm["cfg"].items() if k.startswith("unused")], "kept for rollback")
        self.assertEqual(vm["cfg"]["onboot"], "0", "still not at boot")
        self.assertIn(f"hello-same refreshed: VM {SAME} runs {IMG1} on a fresh root disk (on demand)",
                      self.posts[-1][1])
        self.assertNotIn("swap", self.guests()["hello-same"])

    def test_a_refresh_by_name_swaps_a_running_guest_with_no_drift_too(self):
        self.made()
        before = len(self.calls())
        self.by_name()
        c = self.calls()[before:]
        self.assertIn(f"qemu/{SAME}/status/shutdown", c)
        self.assertRegex(c, rf"qemu/{SAME}/config --scsi0 \S+import-from=pvebakery:import/{IMG1}")
        self.assertEqual(self.vm(SAME)["status"], "running")

    def test_a_new_build_and_the_scheduled_run_leave_a_stopped_guest_stopped(self):
        self.made()
        self.stop()
        before = len(self.calls())
        rc, out = self.run_it()   # build 2: a new image
        self.assertEqual(rc, 0, out)
        self.assertIn(LEFT, out)
        self.assertIn(LEFT, self.scheduled())
        c = self.calls()[before:]
        self.assertNotIn(f"qemu/{SAME}/status/start", c, "never started")
        # Read only (a build reads every guest's image note): nothing written, no up-to-date pass
        self.assertNotRegex(c, rf"pvesh (set|create|delete) \S*qemu/{SAME}/", "nor changed")
        self.assertEqual((self.vm(SAME)["status"], self.guests()["hello-same"]["image"]), ("stopped", IMG1))
        self.by_name()   # the next use takes the new image
        self.assertEqual((self.vm(SAME)["status"], self.guests()["hello-same"]["image"]), ("running", IMG2))
        self.assertIn(f"runs {IMG2} (was {IMG1})", self.posts[-1][1])

    def test_a_running_guest_isnt_swapped_by_a_new_build(self):
        self.made()
        before = len(self.calls())
        self.assertEqual(self.run_it()[0], 0)
        c = self.calls()[before:]
        self.assertNotIn(f"qemu/{SAME}/status/shutdown", c, "in use: left alone")
        self.assertEqual((self.vm(SAME)["status"], self.guests()["hello-same"]["image"]), ("running", IMG1))

    def test_a_failed_swap_onto_a_new_image_isnt_held(self):
        self.made()
        self.assertEqual(self.run_it()[0], 0)   # image 2, left for the next use
        self.node(fail=[f"{SAME}|mountpoint -q /srv/data"])
        self.by_name(rc=1)   # the old disk back
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1)
        self.assertNotIn("Held", self.posts[-1][1])
        self.assertNotIn("hello-same", self.holds(), "only a refresh by name swaps it, and that ignores holds")

    def test_a_cut_off_swap_put_back_names_the_refresh_by_name(self):
        """The scheduled run puts back a swap onto a new image that was cut off, as for any guest; its ❌ says a
        refresh by name tries the new image again, since the scheduled run never will."""
        self.made()
        state = self.guests()
        disk = self.vm(SAME)["cfg"]["scsi0"].split(",")[0]
        state["hello-same"]["swap"] = {"disk": disk, "image": IMG2, "at": pk.stamp(NOW)}
        pk.write_json(pk.GUESTS, state)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW), 1, out.getvalue())
        self.assertNotIn("swap", self.guests()["hello-same"], "put back")
        self.assertIn("`pvebakery refresh hello-same` tries the new image again", self.posts[-1][1])
        self.assertNotIn("the next refresh tries", self.posts[-1][1])


class OnDemandSchema(bakery.TreeCase):

    def on_demand(self, rel, value=True, **kw):
        # Without its refreshWindow, which onDemand refuses (a refresh by name ignores it)
        self.edit(os.path.join("launch-templates", rel),
                  lambda doc: (doc.pop("refreshWindow", None), doc.update(onDemand=value, **kw)))

    def test_a_same_identity_vm_may_be_on_demand(self):
        self.on_demand("hello-same.yml")
        pk.check_all(self.root)

    def test_true_or_false_only(self):
        self.on_demand("hello-same.yml", "yes")
        self.fails("onDemand: true or false")

    def test_not_two_slots(self):
        self.on_demand("hello.yml")
        self.fails("onDemand: same-identity VMs only")

    def test_not_a_container(self):
        self.on_demand("hello-ct.yml")
        self.fails("onDemand: same-identity VMs only")

    def test_not_with_ha(self):
        self.on_demand("hello-same.yml", ha=True, replicate=True)
        self.fails("onDemand: not with ha")

    def test_not_a_warm_pool_or_template_vms(self):
        for rel in ("hello-pool.yml", "runner-ephemeral.yml"):
            with self.subTest(rel):
                self.setUp()
                self.on_demand(rel)
                self.fails("unknown key onDemand")

    def test_not_with_secret_rotation_or_a_refresh_window(self):
        for k, v in (("secretRotation", "auto"), ("refreshWindow", "01:00-05:00")):
            with self.subTest(k):
                self.setUp()
                self.on_demand("hello-same.yml", **{k: v})
                self.fails(f"{k}: not with onDemand")
