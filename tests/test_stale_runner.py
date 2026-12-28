"""A runner whose manifests are behind: the cluster's state.json is the same on every node, but an image's manifest is
this node's own copy, pushed by whichever node was the runner when it was built. A node that was away for a build and
then becomes the runner knows nothing of that build: it must neither prune its image from the other nodes (the
lifecycle), nor refresh the guests that run it down to the newest build it does know.

This node, node1, is the runner; node2 holds the guests (RefreshBase). keep-two's lifecycle.keep is 2."""
import io
import json
import os
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import NOW, OTHER, pk

IMG1, IMG2, IMG3 = (f"img-hello-1.0.0-{n}.qcow2" for n in (1, 2, 3))
BEHIND = "manifests are behind"


class StaleRunner(bakery.RefreshBase):
    def built(self, times):
        for _ in range(times):
            self.assertEqual(self.run_it()[0], 0)

    def manifest(self, n):
        return os.path.join(pk.LIB, "images", "hello", f"1.0.0-{n}.json")

    def elsewhere(self, n, record=True):
        """hello's build <n> as another runner made it while this node was away: its image on node2 and, with
        <record>, its number in state.json. No manifest here."""
        name = f"img-hello-1.0.0-{n}.qcow2"
        with open(os.path.join(self.remote(OTHER), name), "wb") as f:
            f.write(b"another runner's")
        if record:
            st = self.state()
            st["hello"].update(build=n, image=name.removesuffix(".qcow2"))
            pk.write_json(pk.STATE, st)
        return name

    def distribute(self):
        out = []
        with mock.patch.object(pk, "running_images", lambda: set()):   # no guest runs any of them
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        return out

    def on_other(self):
        return sorted(f for f in os.listdir(self.remote(OTHER)) if f.startswith("img-hello-"))

    def refresh_now(self):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW)
        return fails, out.getvalue()

    def alerts(self, text=BEHIND):
        return [t for alert, t in self.posts if alert and text in t]

    # ---- the lifecycle

    def test_a_newer_image_with_no_manifest_here_isnt_taken_for_the_oldest(self):
        """state.json doesn't say (a record from before it kept the build number, say): the file's own build number
        does, since a recipe's only ever grows. Build 3 is the newest, not the first to go."""
        self.built(2)
        self.elsewhere(3, record=False)
        self.distribute()
        self.assertEqual(self.on_other(), [IMG1, IMG2, IMG3], "1 and 2 are the runner's newest two; 3 is newer still")
        self.assertEqual(pk.manifests_behind(), {})

    def test_an_image_with_no_manifest_here_is_placed_by_its_build_number(self):
        """One between two builds this node knows goes after the older of them, not before every known build."""
        self.built(3)   # node2 holds builds 2 and 3
        os.remove(self.manifest(2))   # this node never got build 2's
        self.elsewhere(1, record=False)   # and node2 still holds build 1, which this node has a manifest for
        self.distribute()
        self.assertEqual(self.on_other(), [IMG2, IMG3], "the newest two by build number; build 1 goes")

    def test_a_recipe_built_elsewhere_since_is_not_pruned_and_alerts_once_a_day(self):
        self.built(2)
        self.elsewhere(3)
        baseline = os.path.join(self.d, "nodes", OTHER, "lib", "baselines", "img-hello-1.0.0-3.files.gz")
        os.makedirs(os.path.dirname(baseline), exist_ok=True)
        with open(baseline, "wb") as f:
            f.write(b"its baseline")
        record = os.path.join(pk.CLUSTER_RECORDS, "hello.json")
        os.remove(record)   # the builds' own, naming build 2 as current
        del self.posts[:]
        out = self.distribute()
        out += self.distribute()
        self.assertEqual(self.on_other(), [IMG1, IMG2, IMG3], "nothing of hello's pruned")
        self.assertTrue(os.path.exists(baseline), "nor the baseline of an image this node doesn't know")
        self.assertFalse(os.path.exists(record), "and no record naming build 2 as hello's current image")
        self.assertTrue(any("hello" in line and "not pruned" in line and BEHIND in line for line in out), out)
        self.assertEqual(len(self.alerts()), 1, self.posts)
        self.assertIn("hello (state.json records build 3, the newest manifest here is build 2)", self.alerts()[0])
        self.assertEqual(pk.manifests_behind(), {"hello": (3, 2)})
        # Its manifest arrives (copied from a node that has it): nothing is behind, and the record is written again
        with open(self.manifest(2), encoding="utf-8") as f:
            m = json.load(f)
        m.update(build=3, image="img-hello-1.0.0-3", file=IMG3)
        pk.write_json(self.manifest(3), m)
        self.assertEqual(pk.manifests_behind(), {})
        self.distribute()
        self.assertTrue(os.path.exists(record))

    def removed(self, in_tree=False):
        """state.json's record of a pipeline removed since, with no manifest of it here, and a baseline on each node
        that no image needs. <in_tree>: its recipe is still there."""
        self.built(1)
        st = self.state()
        st["gone"] = {**st["hello"], "recipe": "gone/1.0.0", "build": 1, "image": "img-gone-1.0.0-1"}
        pk.write_json(pk.STATE, st)
        if in_tree:
            self.tree["recipes"]["gone"] = self.tree["recipes"]["hello"]
        old = [os.path.join(lib, "baselines", "img-hello-1.0.0-0.files.gz")
               for lib in (pk.LIB, os.path.join(self.d, "nodes", OTHER, "lib"))]
        for f in old:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as fh:
                fh.write(b"an old baseline")
        del self.posts[:]
        return old

    def held(self, old, distribute=None):
        """A distribute that still counts gone as behind: it says so, and removes no baseline."""
        (distribute or self.distribute)()
        self.assertEqual([os.path.exists(f) for f in old], [True, True])
        self.assertEqual(len(self.alerts("gone (state.json records build 1, no manifest of it is here)")), 1,
                         self.posts)

    def not_held(self, old):
        self.distribute()
        self.assertEqual([os.path.exists(f) for f in old], [False, False], "baselines are removed again")

    def test_a_removed_recipe_with_no_image_left_doesnt_count(self):
        old = self.removed()
        self.not_held(old)
        self.refresh_now()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.state()["gone"]["build"], 1, "its record stays, for its build number")

    def test_a_recipe_still_in_the_tree_counts_with_no_image_left(self):
        self.held(self.removed(in_tree=True))

    def test_a_recipe_only_a_launch_template_names_counts(self):
        old = self.removed()
        self.tree["launch-templates"]["hello-same"]["recipe"] = "gone"
        self.held(old)

    def test_a_removed_recipe_counts_while_another_node_has_an_image_of_it(self):
        old = self.removed()
        image = os.path.join(self.remote(OTHER), "img-gone-1.0.0-1.qcow2")
        with open(image, "wb") as f:
            f.write(b"another runner's")
        self.held(old)
        self.assertTrue(os.path.exists(image))
        os.remove(image)
        self.not_held(old)

    def test_a_removed_recipe_counts_while_a_guest_runs_it(self):
        old = self.removed()

        def distribute():
            with mock.patch.object(pk, "running_images", lambda: {"img-gone-1.0.0-1"}):
                self.assertEqual(pk.distribute(self.tree, log=lambda line: None), 0)
        self.held(old, distribute)
        self.not_held(old)

    def test_a_removed_recipe_counts_while_a_node_cant_be_listed(self):
        """The listing fails once: the node's own prune, later in the same run, works."""
        old = self.removed()
        real, failed = pk.cached_files, []

        def cached_files(node, content):
            if node == OTHER and not failed:
                failed.append(node)
                raise RuntimeError("no answer")
            return real(node, content)
        with mock.patch.object(pk, "cached_files", cached_files):
            self.held(old)
        self.assertEqual(failed, [OTHER])
        self.not_held(old)

    def test_a_pinned_image_with_no_manifest_here_is_kept(self):
        self.built(3)   # node2 holds builds 2 and 3
        os.remove(self.manifest(1))   # this node has no manifest for build 1
        self.elsewhere(1, record=False)   # which node2 still holds
        self.tree["launch-templates"]["hello-same"]["pin"] = IMG1
        self.distribute()
        self.assertEqual(self.on_other(), [IMG1, IMG2, IMG3], "pinned: kept, however old and whatever this node knows")
        del self.tree["launch-templates"]["hello-same"]["pin"]
        self.distribute()
        self.assertEqual(self.on_other(), [IMG2, IMG3], "unpinned: beyond keep, so it goes")

    def test_a_state_that_cant_be_read_prunes_no_recipe_image(self):
        """Fails closed: with state.json unreadable nobody can say this node's manifests are complete."""
        self.built(3)
        self.elsewhere(1, record=False)   # beyond keep on node2
        with open(pk.STATE, "w", encoding="utf-8") as f:
            f.write("{not json")
        del self.posts[:]
        self.distribute()
        self.assertEqual(self.on_other(), [IMG1, IMG2, IMG3])
        self.assertEqual(len(self.alerts("state.json can't be read")), 1, self.posts)
        self.assertIsNone(pk.target_image(self.tree, self.tree["launch-templates"]["hello"]))
        self.assertIsNone(pk.manifests_behind())

    # ---- the guests

    def on_build_2(self):
        """hello's guest on build 2 (VM 9002; 9001, on build 1, stopped), and this node without build 2's manifest."""
        self.enable("hello")
        self.built(2)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2))
        os.remove(self.manifest(2))
        del self.posts[:]

    def test_guests_on_a_newer_build_are_not_refreshed_down(self):
        self.on_build_2()
        fails, out = self.refresh_now()
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2), out)
        self.assertEqual(self.vm(9001)["status"], "stopped", out)
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertEqual(fails, 0, out)
        self.assertIn("refresh hello: not refreshed", out)
        self.assertEqual(len(self.alerts()), 1, self.posts)
        self.assertIn("hello (state.json records build 2, the newest manifest here is build 1)", self.alerts()[0])
        self.assertIn("guests not refreshed while it's behind: hello", self.alerts()[0])
        self.assertEqual(pk.manifests_behind(), {"hello": (2, 1)})
        self.refresh_now()
        self.assertEqual(len(self.alerts()), 1, "once a day")

    def test_an_on_demand_guest_is_named_only_when_its_refresh_was_asked_for(self):
        """The scheduled run leaves an onDemand guest alone whatever the manifests say, so being behind isn't why."""
        self.tree["launch-templates"]["hello-same"].update(onDemand=True, ha=False, replicate=False)
        self.enable("hello-same")
        self.on_build_2()
        line = "refresh hello-same: not refreshed"
        _, out = self.refresh_now()
        self.assertIn("refresh hello: not refreshed", out)
        self.assertNotIn(line, out)
        self.assertNotIn("hello-same", self.alerts()[0])
        out = io.StringIO()
        with redirect_stdout(out):
            pk.refresh_all(self.tree, NOW, ("hello-same",), force=True)
        self.assertIn(line, out.getvalue())
        self.assertIsNone(self.vm(9003), "and not made from an older build")

    def test_the_rest_of_a_refresh_goes_on_while_the_image_change_waits(self):
        """The image the guest runs is its target meanwhile, with or without a manifest here: HA and replication are
        brought in line, and it stays on that image."""
        self.on_build_2()
        self.tree["launch-templates"]["hello"].update(ha=True, replicate=True)
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.node().get("ha"), {"vm:9002": "started"}, out)
        self.assertEqual([j["target"] for j in self.node().get("repl", []) if j["id"].startswith("9002-")],
                         [bakery.LOCAL])
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2), out)

    def test_a_guest_whose_template_moved_to_this_recipe_waits_altogether(self):
        """The image it runs is another recipe's, which the template's other fields may no longer fit."""
        self.on_build_2()
        rows = self.guests()
        rows["hello"]["image"] = "img-other-1.0.0-4.qcow2"
        pk.write_json(pk.GUESTS, rows)
        self.tree["launch-templates"]["hello"].update(ha=True)
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertIn("refresh hello: not refreshed to a newer image: ", out)
        self.assertFalse(self.node().get("ha"), "not even its HA")

    def test_nothing_goes_on_while_state_json_cant_be_read(self):
        self.on_build_2()
        with open(pk.STATE, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.tree["launch-templates"]["hello"].update(ha=True)
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertIn("refresh hello: not refreshed: state.json can't be read", out)
        self.assertFalse(self.node().get("ha"))
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG2))

    def test_an_on_demand_guest_asked_for_by_name_gets_a_fresh_disk_of_its_own_image(self):
        self.tree["launch-templates"]["hello-same"].update(onDemand=True, ha=False, replicate=False)
        self.enable("hello-same")
        self.built(1)

        def by_name():
            with redirect_stdout(io.StringIO()):
                self.assertEqual(pk.refresh_all(self.tree, NOW, ("hello-same",), force=True), 0)
            return self.vm(9003)["cfg"]["scsi0"].split(",")[0]
        first = by_name()
        self.elsewhere(2)
        self.assertNotEqual(by_name(), first, "a fresh root disk, as at any refresh by name")
        self.assertEqual(self.guests()["hello-same"]["image"], IMG1, "of the image it ran")

    def test_a_guest_outside_its_window_or_put_back_isnt_said_to_be_left_for_it(self):
        """The line says an image change was skipped because of the manifests: not for one that waits for its window,
        nor for a cut-off swap put back in this run."""
        self.enable("hello-same")
        self.on_build_2()
        self.tree["launch-templates"]["hello"]["refreshWindow"] = "03:00-04:00"   # NOW is 12:00
        rows = self.guests()
        rows["hello-same"]["swap"] = {"disk": "local-zfs:vm-9003-disk-0", "image": IMG2}
        pk.write_json(pk.GUESTS, rows)
        put_back = []
        self.patch("resume_swap", lambda lt, name, cur, state, log: put_back.append(name))
        _, out = self.refresh_now()
        self.assertIn("refresh hello: outside its window 03:00-04:00", out)
        self.assertEqual(put_back, ["hello-same"])
        self.assertNotIn(": not refreshed", out)

    def test_a_pin_is_still_followed_while_the_manifests_are_behind(self):
        """A pin names its image itself, so nothing is guessed from this node's manifests."""
        self.on_build_2()
        self.tree["launch-templates"]["hello"]["pin"] = IMG1
        fails, out = self.refresh_now()
        self.assertEqual(fails, 0, out)
        self.assertEqual((self.vm(9001)["status"], self.vm(9001)["image"]), ("running", IMG1), out)
        self.assertEqual(self.guests()["hello"]["active"], 9001)
