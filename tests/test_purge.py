"""`pvebakery purge` on a stub cluster (node1 this node and node2 online, node3 offline; node2 is this machine over
the cluster stub's local-ssh, so both see the one stand-in dataset): --storage removes the Proxmox storage, then the
dataset on each online node, only one carrying `storage`'s marker where the config mounts it, and names the offline
node with what to run there; it's refused while a guest's config names the storage, anywhere in it (asked again after
the question), while another storage is inside the dataset, or while an image job runs. --state removes
/etc/pve/priv/pvebakery (here a temporary stand-in), credentials too, once, and never a path holding Proxmox's files,
the site config or the tree; in a directory set elsewhere, only what pvebakery writes. Storage goes first, each part
asks first ([y/N]) unless --yes, and with no terminal and no --yes nothing is removed."""
import fcntl
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk
from stubpve import Stub


class Purge(unittest.TestCase):
    def setUp(self):
        self.stub = Stub.for_test(self, kind="cluster",
                                  state={"nodes": {"node1": "online", "node2": "online", "node3": "offline"},
                                         "files": {}})
        self.d = self.stub.dir
        self.stub.activate(self)   # zfs and pvesh by name, as on a node
        self.base = os.path.join(self.d, "base")   # where the zfs stub mounts rpool/pvebakery
        self.priv = os.path.join(self.d, "priv", "pvebakery")   # /etc/pve/priv/pvebakery
        self.nodes = os.path.join(self.d, "nodes")   # /etc/pve/nodes
        self.tree = os.path.join(self.d, "tree")
        os.makedirs(self.tree)
        for k, v in (("BASE", self.base), ("STORE", os.path.join(self.base, "store")),
                     ("LIB", os.path.join(self.base, "lib")), ("CLUSTER_LIB", os.path.join(self.priv, "lib")),
                     ("STATE", os.path.join(self.priv, "lib", "state.json")), ("CLUSTER_RECORDS", self.priv),
                     ("SECRETS_DIR", os.path.join(self.priv, "secrets")),
                     ("SOURCES_DIR", os.path.join(self.priv, "sources")),
                     ("SSH", self.stub.path("local-ssh")),   # never a real ssh from a test
                     ("PVE_NODES", self.nodes), ("TREE", self.tree)):
            bakery.patch(self, k, v)
        bakery.patch(self, "is_root", lambda: True, "nodeinstall")
        self.stub.in_process(self, pk)
        for n in ("node1", "node2", "node3"):
            for kind in ("qemu-server", "lxc"):
                os.makedirs(os.path.join(self.nodes, n, kind))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pk.setup_storage(log=lambda line: None), (0, True))
        for f in ("hello.json", "secrets/hello-host-key", "sources/op-token"):
            os.makedirs(os.path.dirname(os.path.join(self.priv, f)), exist_ok=True)
            with open(os.path.join(self.priv, f), "w", encoding="utf-8") as fh:
                fh.write("x\n")
        self.stub.clear_calls()

    def main(self, *argv, tty=False, answer=None):
        out, err = io.StringIO(), io.StringIO()
        self.prompts = []

        def ask(prompt):
            self.prompts.append(prompt)
            return answer() if callable(answer) else answer
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: tty)), mock.patch("builtins.input", ask):
            rc = pk.main(["purge", *argv])
        return rc, out.getvalue() + err.getvalue()

    def image(self, where, name):
        with open(os.path.join(self.base, "store", where, name), "w", encoding="utf-8") as f:
            f.write("image\n")

    def guest(self, node, kind, vmid, text):
        path = os.path.join(self.nodes, node, kind, f"{vmid}.conf")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def entries(self):
        return [e["storage"] for e in self.stub.read().get("storages", [])]

    def untouched(self, out):
        """Nothing of the storage's or the state's removed."""
        self.assertIn("pvebakery", self.entries(), out)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "lib", pk.READY)), out)
        self.assertTrue(os.path.isfile(os.path.join(self.priv, "sources", "op-token")), out)
        self.assertNotIn("delete /storage", self.stub.calls())
        self.assertNotIn("zfs destroy", self.stub.calls())

    def test_storage_removes_the_entry_then_each_nodes_dataset(self):
        self.image("import", "img-hello-1.0.0-1.qcow2")
        self.image("import", "debian-13-genericcloud-amd64-20261001-1.qcow2")
        self.image("template/cache", "img-hello-ct-1.0.0-1.tar.zst")
        disk = self.guest("node2", "qemu-server", 9001, "scsi0: local-zfs:vm-9001-disk-0\ntags: pvebakery-guest\n")
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.prompts, [], "--yes asks nothing")
        self.assertRegex(out, r"node1: rpool/pvebakery, with 3 image file\(s\)")
        self.assertRegex(out, r"node2: rpool/pvebakery, with 3 image file\(s\)")
        self.assertNotIn("pvebakery", self.entries())
        calls = self.stub.calls()
        self.assertLess(calls.index("pvesh delete /storage/pvebakery\n"),
                        calls.index("zfs destroy -r rpool/pvebakery\n"),
                        "the storage entry first, so Proxmox never sees it without its dataset")
        self.assertFalse(os.path.exists(self.base))
        self.assertIn("node1: rpool/pvebakery destroyed", out)
        self.assertIn("node2: rpool/pvebakery already gone", out)   # the stand-in's two nodes share one dataset
        self.assertIn("node3 not reached: once it's back, run pvebakery purge --storage again (or, on node3, "
                      "zfs destroy -r rpool/pvebakery)", out)
        self.assertTrue(os.path.isfile(os.path.join(self.priv, "lib", "state.json")), "--state wasn't asked for")
        self.assertTrue(os.path.isfile(disk), "a guest is never touched")
        # Again: nothing left, nothing removed.
        self.stub.clear_calls()
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("the Proxmox storage pvebakery (dir " + self.base + "/store), cluster-wide: not there", out)
        self.assertIn("node1: no rpool/pvebakery: nothing to destroy", out)
        self.assertNotIn("delete /storage", self.stub.calls())
        self.assertNotIn("zfs destroy", self.stub.calls())

    def test_storage_refused_while_a_guest_names_it_anywhere_in_its_config(self):
        self.guest("node2", "qemu-server", 9001, "cicustom: user=pvebakery:snippets/pvebakery-user.yml\n"
                                                 "scsi0: local-zfs:vm-9001-disk-0\n")
        # On an offline node, in a snapshot's section
        self.guest("node3", "lxc", 9002, "rootfs: local-zfs:subvol-9002-disk-0\n\n[before]\n"
                                         "mp0: pvebakery:snippets/x,mp=/x\n")
        # Not a user: the image note and tag, and another storage whose name ends in the id
        self.guest("node1", "qemu-server", 9003, "#pvebakery-image%3A img-hello-1.0.0-1\ntags: pvebakery-guest\n"
                                                 "ide2: notpvebakery:iso/x.iso,media=cdrom\n")
        rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("--storage refused: guest(s) 9001, 9002 name pvebakery: in their config", out)
        self.assertIn("--state not done: the storage part didn't finish", out)
        self.untouched(out)
        self.assertTrue(os.path.isdir(self.priv))

    def test_refused_while_an_image_job_runs(self):
        run = os.path.join(self.priv, "lib", "run.json")
        with open(run, "w", encoding="utf-8") as f:
            json.dump({"node": "node2", "pid": 1, "what": "build hello", "started": time.time()}, f)
        for part in ("--storage", "--state"):
            rc, out = self.main(part, "--yes")
            self.assertEqual(rc, 1, out)
            self.assertIn("refused: an image job runs on node2; nothing removed", out)
        os.remove(run)
        with open(os.path.join(self.base, "lib", "run.lock"), "w") as lock:   # a job on this node
            fcntl.flock(lock, fcntl.LOCK_EX)
            rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("refused: an image job runs here", out)
        with pk.JobLock("hello") as lock:   # as a build holds it now: shared, and purge still waits for it
            self.assertTrue(lock.take())
            rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("refused: an image job runs here", out)
        self.untouched(out)

    def test_a_dataset_without_the_marker_or_mounted_elsewhere_is_left(self):
        os.remove(os.path.join(self.base, "lib", pk.READY))
        rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("node1: rpool/pvebakery left alone: " + self.base + "/lib has no .initialized", out)
        self.assertIn("rpool/pvebakery left on node1, node2", out)
        self.assertNotIn("zfs destroy", self.stub.calls())
        self.assertTrue(os.path.isdir(os.path.join(self.base, "store")))
        self.assertNotIn("pvebakery", self.entries(), "the storage entry is pvebakery's whatever the datasets")
        self.assertTrue(os.path.isdir(self.priv), "no state removed after a storage part that didn't finish")
        open(os.path.join(self.base, "lib", pk.READY), "w").close()
        open(os.path.join(self.d, "unmounted"), "w").close()
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("node1: rpool/pvebakery left alone: it isn't mounted at " + self.base, out)
        self.assertNotIn("zfs destroy", self.stub.calls())

    def test_an_unreachable_node_is_named_and_skipped(self):
        ssh = os.path.join(self.d, "ssh-node2-down")
        with open(ssh, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\necho 'ssh: connect to host node2 port 22: No route to host' >&2\nexit 255\n")
        os.chmod(ssh, 0o755)
        bakery.patch(self, "SSH", ssh)
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("node2: unreachable (ssh: connect to host node2 port 22: No route to host): skipped", out)
        self.assertIn("node2 not reached: once it's back", out)
        self.assertIn("node1: rpool/pvebakery destroyed", out)

    def test_a_dataset_holding_other_datasets_or_a_disk_pool_is_never_destroyed(self):
        # storage.dataset set to an existing dataset: pvebakery storage takes it over, but what else is in it stays.
        st = self.stub.read()
        st["storages"].append({"storage": "local-zfs", "type": "zfspool", "pool": "rpool/pvebakery/data"})
        self.stub.write(st)
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("--storage refused: rpool/pvebakery holds the pool of storage(s) local-zfs", out)
        self.untouched(out)
        st["storages"] = [e for e in st["storages"] if e["storage"] != "local-zfs"]
        self.stub.write(st)
        with open(os.path.join(self.d, "datasets"), "a", encoding="utf-8") as f:
            f.write("rpool/pvebakery/vm-9001-disk-0\n")
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("node1: rpool/pvebakery left alone: it holds datasets pvebakery storage doesn't make: "
                      "rpool/pvebakery/vm-9001-disk-0", out)
        self.assertNotIn("zfs destroy", self.stub.calls())
        self.assertTrue(os.path.isdir(os.path.join(self.base, "store")))

    def test_storage_refused_while_another_storage_is_inside_the_dataset(self):
        """A storage under another ID at the same path (storage.pve_id changed since, say): its guests' configs name
        that ID, so looking for storage.pve_id alone finds none of them."""
        st = self.stub.read()
        st["storages"].append({"storage": "oldname", "type": "dir", "path": os.path.join(self.base, "store") + "/"})
        self.stub.write(st)
        self.guest("node2", "qemu-server", 9001, "ide2: oldname:iso/x.iso,media=cdrom\n")
        rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"--storage refused: other storage(s) are inside {self.base}: oldname ({self.base}/store/)", out)
        self.untouched(out)
        # Beside it, not inside: no reason to refuse
        st["storages"][-1]["path"] = self.base + "-other/store"
        self.stub.write(st)
        rc, out = self.main("--storage", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.entries(), ["oldname"])

    def test_storage_refused_when_a_guest_names_it_while_the_question_waits(self):
        def launch_one():
            self.guest("node1", "qemu-server", 9001, "cicustom: user=pvebakery:snippets/pvebakery-user.yml\n")
            return "y"
        rc, out = self.main("--storage", "--state", tty=True, answer=launch_one)
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.prompts), 1, out)
        self.assertIn("--storage refused: guest(s) 9001 name pvebakery: in their config", out)
        self.untouched(out)

    def test_asks_each_part_first_and_never_without_a_terminal(self):
        self.image("import", "img-hello-1.0.0-1.qcow2")
        rc, out = self.main("--storage", "--state")
        self.assertEqual(rc, 1, out)
        self.assertIn("no terminal to ask: nothing removed (--yes removes without asking)", out)
        self.assertEqual(self.prompts, [])
        self.untouched(out)
        rc, out = self.main("--storage", "--state", tty=True, answer="n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.prompts), 1, "no state asked about once the storage stays")
        self.assertIn("node1 (1 image file(s)), node2 (1 image file(s))", self.prompts[0])
        self.assertTrue(self.prompts[0].endswith("? [y/N] "), self.prompts[0])
        self.untouched(out)
        rc, out = self.main("--storage", "--state", tty=True, answer="y")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.prompts), 2, out)
        self.assertIn("the secret sources' credentials in it included", self.prompts[1])
        self.assertFalse(os.path.exists(self.base))
        self.assertFalse(os.path.exists(self.priv))

    def test_state_removes_the_clusters_state_and_credentials_once(self):
        rc, out = self.main("--state", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{self.priv}: the image library's state, the records, the secrets guests were given, the "
                      "secret sources' credentials", out)
        self.assertFalse(os.path.exists(self.priv))
        self.assertTrue(os.path.isdir(self.tree), "never the tree")
        self.assertIn("pvebakery", self.entries(), "--storage wasn't asked for")
        self.assertTrue(os.path.isdir(os.path.join(self.base, "store")))
        self.assertNotIn("ssh", self.stub.calls(), "once for the cluster: no node is asked")
        rc, out = self.main("--state", "--yes")
        self.assertEqual((rc, out.strip()), (0, "pvebakery purge --state: nothing to remove"))

    def test_state_never_removes_a_path_holding_the_config_or_the_tree(self):
        bakery.patch(self, "CLUSTER_RECORDS", self.d)   # holds the tree
        rc, out = self.main("--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"--state refused: {self.d} holds or is part of what it never removes", out)
        self.assertTrue(os.path.isdir(self.priv))
        for records in ("/etc/pve/firewall", "/etc/pve/priv", os.path.join(self.tree, "records")):
            bakery.patch(self, "CLUSTER_RECORDS", records)   # elsewhere in /etc/pve, Proxmox's priv, in the tree
            rc, out = self.main("--state", "--yes")
            self.assertEqual(rc, 1, out)
            self.assertIn(f"--state refused: {records} holds or is part of", out)
        with tempfile.TemporaryDirectory() as t:
            conf = os.path.join(t, "pvebakery.yaml")
            open(conf, "w").close()
            bakery.patch(self, "CONFIG_FILE", conf)
            bakery.patch(self, "CLUSTER_RECORDS", t)
            rc, out = self.main("--state", "--yes")
            self.assertEqual(rc, 1, out)
            self.assertTrue(os.path.isfile(conf))

    def put(self, *path, text="x\n"):
        path = os.path.join(*path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_state_keeps_other_files_in_a_records_directory_set_elsewhere(self):
        """state.records set to a directory that isn't pvebakery's alone: only the files pvebakery writes go, and what
        stays is named."""
        shared = os.path.join(self.d, "shared")
        bakery.patch(self, "CLUSTER_RECORDS", shared)
        ours = [self.put(shared, "hello.json", text='{"current": {"image": "img-hello-1.0.0-1"}, "previous": null}\n'),
                self.put(shared, "sources", ".fingerprint-key")]
        theirs = [self.put(shared, "notes.txt"), self.put(shared, "other.json", text='{"current": 1}\n'),
                  self.put(shared, "broken.json", text="{"), self.put(shared, "backups", "hello.json")]
        rc, out = self.main("--state", tty=True, answer="y")
        self.assertEqual(rc, 0, out)
        self.assertEqual([f for f in theirs if not os.path.isfile(f)], [], out)
        self.assertEqual([f for f in ours if os.path.exists(f)], [], out)
        self.assertFalse(os.path.exists(os.path.join(shared, "sources")), "emptied, so it goes too")
        self.assertIn(f"{shared} left: it still holds backups, broken.json, notes.txt, other.json", out)
        self.assertFalse(os.path.exists(os.path.join(self.priv, "lib")), "in pvebakery's own directory: whole, as ever")
        self.assertFalse(os.path.exists(os.path.join(self.priv, "sources")))

    def test_state_keeps_other_files_in_state_and_secrets_directories_set_elsewhere(self):
        """The same for state.dir and secrets.dir; the secrets were put there by hand, so all of them stay, named."""
        lib, secrets = os.path.join(self.d, "etc", "state"), os.path.join(self.d, "etc", "secrets")
        bakery.patch(self, "CLUSTER_LIB", lib)
        bakery.patch(self, "SECRETS_DIR", secrets)
        ours = [self.put(lib, "state.json", text="{}\n"), self.put(lib, "guests.json.new", text="{}\n")]
        theirs = [self.put(lib, "inventory.json", text="{}\n"), self.put(secrets, "app-password")]
        rc, out = self.main("--state", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual([f for f in theirs if not os.path.isfile(f)], [], out)
        self.assertEqual([f for f in ours if os.path.exists(f)], [], out)
        self.assertIn(f"{lib} left: it still holds inventory.json", out)
        self.assertIn(f"{secrets} left: it still holds app-password", out)
        self.assertFalse(os.path.exists(self.priv))

    def test_state_in_directories_of_its_own_set_elsewhere_goes_altogether(self):
        """Every directory set elsewhere, one inside another, with nothing in them but what pvebakery writes."""
        top = os.path.join(self.d, "elsewhere")
        lib, secrets = os.path.join(top, "lib"), os.path.join(top, "secrets")
        for k, v in (("CLUSTER_RECORDS", top), ("CLUSTER_LIB", lib), ("SECRETS_DIR", secrets)):
            bakery.patch(self, k, v)
        self.put(top, "hello.json", text='{"current": {}, "previous": {}}\n')
        for f in pk.module("purge").STATE_FILES:
            self.put(lib, f, text="{}\n")
        os.makedirs(secrets)
        os.remove(os.path.join(lib, "run.json"))   # no job runs
        rc, out = self.main("--state", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(top), out)
        self.assertNotIn(" left", out)

    def test_state_with_nothing_of_its_own_elsewhere_only_names_what_stays(self):
        shared = os.path.join(self.d, "shared")
        for k in ("CLUSTER_RECORDS", "CLUSTER_LIB", "SECRETS_DIR"):
            bakery.patch(self, k, shared)
        bakery.patch(self, "SOURCES_DIR", os.path.join(self.d, "none", "pvebakery", "sources"))
        kept = [self.put(shared, f"file{n:02}") for n in range(12)]
        rc, out = self.main("--state", tty=True)
        self.assertEqual((rc, self.prompts), (0, []), out)
        self.assertIn("pvebakery purge --state: nothing to remove", out)
        self.assertRegex(out, r"shared left: it still holds file00, .*, file09 and 2 more \(not removed")
        self.assertEqual([f for f in kept if not os.path.isfile(f)], [])

    def test_state_says_which_file_elsewhere_it_could_not_remove(self):
        lib = os.path.join(self.d, "state")
        bakery.patch(self, "CLUSTER_LIB", lib)
        stuck = self.put(lib, "state.json", text="{}\n")
        real = os.remove

        def remove(path, *a, **kw):
            if path == stuck:
                raise PermissionError(13, "Permission denied", path)
            return real(path, *a, **kw)
        with mock.patch("os.remove", remove):
            rc, out = self.main("--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"--state: removing {stuck} FAILED", out)
        self.assertIn(f"{lib} left: it still holds state.json", out)

    def test_every_state_file_is_one_purge_knows(self):
        """Each file a module keeps in state.dir: one missing from STATE_FILES would stay behind."""
        paths = [pk.STATE, pk.PARENTS_RECORD, pk.guests_path(), pk.daily_path(), pk.run_path(), pk.queue_path(),
                 pk.holds_path(), pk.idle_path(), pk.backoff_path(pk.STATE), pk.refs_sidecar_path(pk.STATE)]
        self.assertEqual(sorted(map(os.path.basename, paths)), sorted(pk.module("purge").STATE_FILES))

    def test_needs_a_part_and_root(self):
        rc, out = self.main()
        self.assertEqual(rc, 2, out)
        self.assertIn("say what goes: --storage, --state or both", out)
        bakery.patch(self, "is_root", lambda: False, "nodeinstall")
        rc, out = self.main("--storage", "--state", "--yes")
        self.assertEqual(rc, 1, out)
        self.assertIn("needs root", out)
        self.untouched(out)


if __name__ == "__main__":
    unittest.main()
