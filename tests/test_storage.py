"""The pipeline's own storage (storage.setup_storage(), `pvebakery storage`) on a stub cluster (node1 and node2 online,
node3 offline): the datasets made on every online node through the node-side script (locally, and over the
cluster stub's local-ssh for the other node), the READY marker, the Proxmox storage entry added once, a stop
without the pool or a mount, an entry of another shape refused, one run at a time per node; and storage_ready(),
which every other root command needs."""
import fcntl
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk
from stubpve import Stub


class Storage(unittest.TestCase):
    def setUp(self):
        self.stub = Stub.for_test(self, kind="cluster",
                                  state={"nodes": {"node1": "online", "node2": "online", "node3": "offline"},
                                         "files": {}})
        self.d = self.stub.dir
        self.stub.activate(self)   # zfs, flock's callers and pvesh by name, as on a node
        self.base = os.path.join(self.d, "base")   # where the zfs stub mounts the dataset (default rpool/pvebakery)
        for k, v in (("BASE", self.base), ("STORE", os.path.join(self.base, "store")),
                     ("LIB", os.path.join(self.base, "lib")), ("CLUSTER_LIB", os.path.join(self.d, "clib")),
                     ("STATE", os.path.join(self.d, "clib", "state.json")),
                     ("SSH", self.stub.path("local-ssh")),   # never a real ssh from a test
                     ("TREE", pk.TREE)):   # main() sets it from --root
            bakery.patch(self, k, v)
        self.assertEqual((pk.DATASET, pk.POOL), ("rpool/pvebakery", "rpool"))
        self.posts = []
        bakery.patch(self, "slack", lambda text, alert: pk.journal(text) or self.posts.append((alert, text)) or True)
        self.stub.in_process(self, pk)

    def state(self, st=None, **kw):
        if st is None:
            st = self.stub.read()
        st.update(kw)
        return self.stub.write(st)

    def calls(self):
        return self.stub.calls()

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            rc = pk.main(["--root", bakery.TREE, *argv])
        return rc, out.getvalue() + err.getvalue()

    def storage(self):
        return self.main("storage")

    def test_storage_sets_up_the_datasets_and_the_storage_entry(self):
        rc, out = self.storage()
        self.assertEqual(rc, 0, out)
        for d in ("import", "template/cache", "snippets"):
            self.assertTrue(os.path.isdir(os.path.join(self.base, "store", d)), d)
        calls = self.calls()
        self.assertIn("zfs create -o quota=50G -o com.sun:auto-snapshot=false rpool/pvebakery", calls)
        for c in ("store", "lib", "log"):
            self.assertIn(f"zfs create rpool/pvebakery/{c}\n", calls)
        self.assertIn("zfs set primarycache=metadata compression=lz4 recordsize=1M rpool/pvebakery/store", calls)
        (entry,) = self.state()["storages"]
        self.assertEqual((entry["storage"], entry["type"], entry["path"]),
                         ("pvebakery", "dir", self.base + "/store"))
        a = entry["args"]
        self.assertEqual(a[a.index("--content") + 1], "import,vztmpl,snippets")
        self.assertEqual(a[a.index("--is_mountpoint") + 1], "yes")
        self.assertEqual(a[a.index("--create-base-path") + 1], "0", "never a directory on the root disk")
        self.assertIn("storage: node3 offline, skipped", out)
        # The other online node ran the script too, over its ssh (here the same directories: nothing left to make)
        self.assertEqual(calls.count("zfs list -H -o name rpool\n"), 2, "node1 and node2 each checked the pool")
        self.assertNotIn("FAILED", out)
        # Again: nothing made, nothing changed.
        self.stub.clear_calls()
        rc, out = self.storage()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("created", out)
        self.assertNotIn("zfs create", self.calls())
        self.assertNotIn("create /storage", self.calls())

    def test_storage_sets_up_a_new_node(self):
        rc, out = self.storage()
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "lib", pk.READY)))
        self.assertEqual(pk.READY, ".initialized")

    def test_storage_stops_without_the_pool(self):
        open(os.path.join(self.d, "nopool"), "w").close()
        rc, out = self.storage()
        self.assertEqual(rc, 2, out)
        self.assertFalse(os.path.exists(os.path.join(self.base, "store")), "nothing written under the mountpoint")
        self.assertFalse(os.path.exists(os.path.join(self.base, "lib", pk.READY)))
        self.assertNotIn("storages", self.state())
        self.assertIn("zfs list -H -o name rpool\n", self.calls(), "the pool checked first")
        self.assertNotIn("zfs create", self.calls())

    def test_storage_fails_if_a_dataset_isnt_mounted(self):
        open(os.path.join(self.d, "unmounted"), "w").close()
        rc, out = self.storage()
        self.assertEqual(rc, 2, out)
        self.assertIn("isn't mounted at", out)
        self.assertFalse(os.path.exists(os.path.join(self.base, "store", "import")))
        self.assertFalse(os.path.exists(os.path.join(self.base, "lib", pk.READY)))
        self.assertNotIn("storages", self.state())

    def test_storage_entry_of_another_shape_is_left_alone_and_fails(self):
        store = os.path.join(self.base, "store")
        right = {"storage": "pvebakery", "type": "dir", "path": store, "content": "snippets,import,vztmpl",
                 "is_mountpoint": "yes"}
        for wrong in ({"path": "/var/lib/vz"}, {"is_mountpoint": None}, {"content": "import"}, {"shared": 1}):
            entry = {k: v for k, v in {**right, **wrong}.items() if v is not None}
            self.state(storages=[entry])
            self.stub.clear_calls()
            rc, out = self.storage()
            self.assertEqual(rc, 2, wrong)
            self.assertIn("exists but isn't the dir storage at " + store, out, wrong)
            self.assertNotIn("create /storage", self.calls(), wrong)
            self.assertEqual(self.state()["storages"], [entry], f"{wrong}: not changed")
        self.state(storages=[right])   # its own shape, content in any order, shared left out: accepted as it is
        rc, out = self.storage()
        self.assertEqual(rc, 0, out)

    def test_storage_refuses_a_second_run_on_a_node(self):
        os.makedirs(self.base, exist_ok=True)
        with open(os.path.join(self.base, ".storage.lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)   # a run the runner gave up on, still going on the node
            rc, out = self.storage()
        self.assertEqual(rc, 2, out)
        self.assertIn("another storage run is still going here", out)
        self.assertFalse(os.path.exists(os.path.join(self.base, "lib", pk.READY)))
        self.assertNotIn("storages", self.state())

    def test_root_commands_refuse_without_the_datasets(self):
        lib = os.path.join(self.d, "imlib")
        os.makedirs(lib)
        sources = os.path.join(self.d, "sources.json")
        with open(sources, "w", encoding="utf-8") as f:
            json.dump(bakery.SOURCES, f)
        err = io.StringIO()
        with mock.patch.object(pk, "MOUNTS", (self.d,)), mock.patch.object(pk, "LIB", lib), \
                mock.patch.object(sys, "stderr", err), redirect_stdout(io.StringIO()):
            for argv in (["summary"], ["distribute"], ["refresh"], ["cache"], ["run", "--due"], ["run", "hello"],
                         ["run", "--dry-run"]):
                self.assertEqual(pk.main(["--root", bakery.TREE, *argv]), 1, argv)
            self.assertIn(f"{self.d} isn't mounted", err.getvalue())
            with mock.patch.object(pk, "MOUNTS", ("/",)):   # mounted, but `storage` hasn't set it up yet
                self.assertEqual(pk.main(["--root", bakery.TREE, "summary"]), 1)
            self.assertIn(f"has no {pk.READY}", err.getvalue())
            self.assertEqual(pk.main(["--root", bakery.TREE, "check"]), 0, "CI's check needs no node")
            self.assertEqual(pk.main(["--root", bakery.TREE, "run", "--dry-run", "--state", "/nonexistent",
                                      "--sources-file", sources, "--now", "2026-10-16T12:00"]), 0,
                             "a dry run given its own state reads nothing else here")
        self.assertNotIn("download-url", self.calls())
        self.assertTrue(self.posts and all(alert and "didn't run" in text for alert, text in self.posts),
                        "the summary timer's refusal is an alert")


if __name__ == "__main__":
    unittest.main()
