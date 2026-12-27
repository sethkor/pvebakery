"""The parent image cache (parents.cache(), `pvebakery cache`): every recipe's parent, newest build, on every online
node of a stub cluster (node1 and node2 online, node3 offline), with the checksum, a time budget, and the record of
what was cached where."""
import dataclasses
import glob
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import NOW, SOURCES, VM_PARENT, pk
from stubpve import Stub

VM_SRC = dict(VM_PARENT)
LXC_SRC = dict(bakery.SOURCES["debian-13-standard"])


class Cache(unittest.TestCase):
    def setUp(self):
        self.stub = Stub.for_test(self, kind="cluster",
                                  state={"nodes": {"node1": "online", "node2": "online", "node3": "offline"},
                                         "files": {}})
        self.d = self.stub.dir
        self.stub.activate(self)   # the stubs first on PATH: pvesh and pvesm by name
        self.record = os.path.join(self.d, "parents.json")
        self.tree = bakery.tree()
        self.lxc_recipes = {n: vs for n, vs in self.tree["recipes"].items()
                            if all(r["parent"] == "debian-13-standard" for r in vs.values())}
        # The VM parent's tests: one parent, Debian's (resolve answers VM_SRC for every source); the LXC one has its
        # own below
        self.tree["recipes"] = {n: vs for n, vs in self.tree["recipes"].items()
                                if all(r["parent"] == "debian-13-genericcloud" for r in vs.values())}
        self.src = dict(VM_SRC)
        bakery.patch(self, "resolve", lambda s: self.src if isinstance(self.src, dict) else self.src())
        bakery.patch(self, "CLUSTER_LIB", os.path.join(self.d, "clib"))
        self.stub.in_process(self, pk)

    def state(self, st=None, **kw):
        if st is None:
            st = self.stub.read()
        st.update(kw)
        return self.stub.write(st)

    def calls(self):
        return self.stub.calls()

    def run_cache(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            fails = pk.cache(self.tree, self.record, NOW)
        return fails, out.getvalue() + err.getvalue()

    def rec(self):
        with open(self.record, encoding="utf-8") as f:
            return json.load(f)

    def test_the_lxc_parent_comes_through_pveams_signed_index(self):
        self.tree["recipes"] = self.lxc_recipes
        self.src = dict(LXC_SRC)
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn("debian-13-standard 13.6-1 on node2: downloaded", out)
        self.assertIn("create /nodes/node2/aplinfo --storage pvebakery --template "
                      "debian-13-standard_13.6-1_amd64.tar.zst", self.calls())
        self.assertNotIn("download-url", self.calls())
        self.assertEqual(self.run_cache()[0], 0)
        self.assertEqual(self.calls().count("/aplinfo"), 2, "cached on each online node once")

    def test_downloads_on_every_online_node_with_the_checksum(self):
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn("node3 offline, skipped", out)
        self.assertIn("debian-13-genericcloud 20261015-2632 on node1: downloaded", out)
        self.assertIn("debian-13-genericcloud 20261015-2632 on node2: downloaded", out)
        c = self.calls()
        self.assertIn(f"create /nodes/node2/storage/pvebakery/download-url --content import "
                      f"--filename {VM_SRC['file']} "
                      f"--url {VM_SRC['url']} --checksum {VM_SRC['sha512']} --checksum-algorithm sha512", c)
        self.assertNotIn("/nodes/node3/", c)
        r = self.rec()["debian-13-genericcloud"]
        b = r["builds"]["20261015-2632"]
        self.assertEqual((r["newest"], b["sha512"], sorted(b["nodes"])),
                         ("20261015-2632", VM_SRC["sha512"], ["node1", "node2"]))
        self.assertIn("pvebakery: debian-13-genericcloud 20261015-2632 on node1, node2 (downloaded on node1, node2)", out)

    def test_the_download_checksum_is_the_parents_algorithm(self):
        """download-url gets the digest and algorithm the parent's descriptor names (a sha256 upstream's here)."""
        p = pk.BUILTIN["debian-13-genericcloud"]
        sha256 = "e" * 64
        self.src = {k: v for k, v in VM_SRC.items() if k != "sha512"} | {"sha256": sha256}
        with mock.patch.dict(pk.BUILTIN, {p.name: dataclasses.replace(p, checksum="sha256")}):
            fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn(f"--checksum {sha256} --checksum-algorithm sha256", self.calls())
        self.assertEqual(self.rec()["debian-13-genericcloud"]["builds"]["20261015-2632"]["sha256"], sha256)

    def test_second_run_downloads_nothing(self):
        self.run_cache()
        self.stub.clear_calls()
        fails, out = self.run_cache()
        self.assertEqual(fails, 0)
        self.assertIn("on node1: cached", out)
        self.assertNotIn("create", self.calls())
        self.assertEqual(self.rec()["debian-13-genericcloud"]["builds"]["20261015-2632"]["nodes"]["node1"],
                         "2026-10-16T02:00Z", "first cached time kept (NOW in UTC)")
        self.assertIn("pvebakery: debian-13-genericcloud 20261015-2632 on node1, node2\n", out, "nothing downloaded")

    def test_one_node_failing_doesnt_stop_the_others(self):
        self.state(fail=["node1"])
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("on node1: FAILED: CalledProcessError: download failed: checksum mismatch", out)
        self.assertIn("on node2: downloaded", out)
        self.assertEqual(sorted(self.rec()["debian-13-genericcloud"]["builds"]["20261015-2632"]["nodes"]), ["node2"])

    def test_a_download_that_says_ok_but_leaves_no_file_fails(self):
        self.state(lose=["node2"])
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("not in pvebakery on node2 after the download", out)

    def test_new_build_is_added_and_the_old_one_stays_listed(self):
        self.run_cache()
        self.src = {**VM_SRC, "version": "20261101-2700", "file": "debian-13-genericcloud-amd64-20261101-2700.qcow2"}
        self.state(fail=["node2"])
        fails, _ = self.run_cache()
        self.assertEqual(fails, 1)
        r = self.rec()["debian-13-genericcloud"]
        self.assertEqual(r["newest"], "20261101-2700")
        self.assertEqual(sorted(r["builds"]["20261101-2700"]["nodes"]), ["node1"])
        self.assertEqual(sorted(r["builds"]["20261015-2632"]["nodes"]), ["node1", "node2"],
                         "still on disk: still listed")

    def test_too_little_free_space_skips_the_download(self):
        self.state(avail={"node1": 4 * 2**30})
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("on node1: FAILED: RuntimeError: only 4.0 GiB free in pvebakery (needs 10); "
                      "not downloading", out)
        self.assertNotIn("create /nodes/node1/", self.calls())
        self.assertIn("on node2: downloaded", out)

    def test_time_budget_fails_the_rest_instead_of_the_deploy(self):
        with mock.patch.object(pk, "CACHE_BUDGET", 0):
            fails, out = self.run_cache()
        self.assertEqual(fails, 2)
        self.assertIn("the step's 0 s are used up", out)
        self.assertNotIn("create", self.calls())

    def test_download_timeout_never_past_the_budget(self):
        seen = []
        real = pk.pvesh

        def spy(*a, timeout=120):
            if a[0] == "create":
                seen.append(timeout)
            return real(*a, timeout=timeout)
        with mock.patch.object(pk, "CACHE_BUDGET", 200), mock.patch.object(pk, "pvesh", spy):
            self.run_cache()
        self.assertTrue(seen and all(t <= 200 for t in seen), seen)

    def test_unreachable_source_keeps_the_cache_but_fails_when_there_is_none(self):
        def down():
            raise OSError("timed out")
        self.src = down
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("nothing cached yet", out)
        self.src = dict(VM_SRC)
        self.run_cache()
        self.src = down
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn("keeping 20261015-2632", out)
        self.assertEqual(self.rec()["debian-13-genericcloud"]["newest"], "20261015-2632")

    def test_a_checksum_file_that_doesnt_verify_keeps_the_cache_and_downloads_nothing(self):
        """resolve raises Unverified for a signature that doesn't verify (upstream.verify_signed): the parent fails
        like an unreachable one, keeping the build it has, says "unverified", and no download starts from the
        unverified digest."""
        def unverified():
            raise pk.Unverified("SHA256SUMS.gpg doesn't verify SHA256SUMS")   # a signed parent's; this tree's is Debian
        self.src = unverified
        fails, out = self.run_cache()
        self.assertEqual(fails, 1, out)
        self.assertIn("source unverified (Unverified: SHA256SUMS.gpg", out)
        self.assertNotIn("download-url", self.calls(), "no download from an unverified digest")
        self.src = dict(VM_SRC)
        self.run_cache()
        self.src = unverified
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn("keeping 20261015-2632", out)
        self.assertEqual(self.rec()["debian-13-genericcloud"]["newest"], "20261015-2632")

    def test_no_node_list_is_a_clean_failure(self):
        os.remove(self.stub.state_file)   # the stub pvesh then fails on every call
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("can't list the cluster's nodes", out)

    def test_unexpected_json_fails_that_node_only(self):
        self.state(avail={"node1": None})
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn("on node1: FAILED: TypeError", out)
        self.assertIn("on node2: downloaded", out)
        self.assertEqual(sorted(self.rec()["debian-13-genericcloud"]["builds"]["20261015-2632"]["nodes"]), ["node2"])

    def test_a_returned_upid_is_waited_for(self):
        upid = "UPID:node2:000A1B2C:0F00BA12:670F0000:download:debian.qcow2:root@pam:"
        self.state(print=upid)
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn(f"get /nodes/node2/tasks/{upid}/status", self.calls())

    def test_a_upid_is_read_whole(self):
        """Whatever its worker ID holds: a cut-off one makes pvesh refuse the status call, so a move that worked was
        taken as failed (a data volume's reassign on Proxmox VE 9.3.1, 2026-12-23)."""
        for upid in ("UPID:node1:00002A0C:00024B7A:6B2BEA97:qmmove:9001-scsi1>9002-scsi1:root@pam:",
                     "UPID:node1:00002A0C:00024B7A:6B2BEA97:vzcreate:9001:root@pam!token-1:",
                     "UPID:node1:00002A0C:00024B7A:6B2BEA97:aptupdate::root@pam:"):
            for out in (upid, f'"{upid}"\n', f"moving\n{upid}\nTASK OK\n"):
                with self.subTest(out=out):
                    self.assertEqual(pk.UPID.findall(out), [upid])

    def test_a_returned_upid_that_failed_fails_the_node(self):
        self.state(print="UPID:node2:1:2:3:download:x:root@pam:",
                   task={"status": "stopped", "exitstatus": "checksum mismatch"})
        fails, out = self.run_cache()
        self.assertEqual(fails, 2)
        self.assertIn("ended: checksum mismatch", out)

    def test_a_task_still_running_at_the_limit_fails_the_node(self):
        self.state(print="UPID:node2:1:2:3:download:x:root@pam:", task={"status": "running"})
        with mock.patch.object(pk, "TASK_POLL", 0.01), mock.patch.object(pk, "DOWNLOAD_TIMEOUT", 0.05):
            fails, out = self.run_cache()
        self.assertEqual(fails, 2)
        self.assertIn("still running after", out)

    def test_no_second_download_while_one_runs(self):
        self.state(busy={"node1": VM_SRC["file"]})
        fails, out = self.run_cache()
        self.assertEqual(fails, 1)
        self.assertIn(f"on node1: FAILED: RuntimeError: a download of {VM_SRC['file']} is still running there", out)
        self.assertNotIn("create /nodes/node1/", self.calls())
        self.assertIn("on node2: downloaded", out)

    def test_another_files_download_doesnt_block_the_cache(self):
        self.state(busy={"node1": "debian-13.1.0-amd64-netinst.iso"})   # an ISO started by hand
        fails, out = self.run_cache()
        self.assertEqual(fails, 0, out)
        self.assertIn("on node1: downloaded", out)

    def test_unreadable_record_starts_again(self):
        for bad in ("{truncated", '{"debian-13-genericcloud": {"version": "x"}}', "[]"):
            for f in glob.glob(self.record + ".bad-*"):
                os.remove(f)
            with open(self.record, "w", encoding="utf-8") as f:
                f.write(bad)
            with mock.patch.object(pk, "slack", return_value=True) as sl:
                fails, out = self.run_cache()
            self.assertEqual(fails, 0, bad)
            self.assertIn("builds", self.rec()["debian-13-genericcloud"], bad)
            kept = glob.glob(self.record + ".bad-*")
            self.assertEqual(len(kept), 1, f"{bad}: the old one kept beside it")
            with open(kept[0], encoding="utf-8") as f:
                self.assertEqual(f.read(), bad)
            (text,), kw = sl.call_args
            self.assertIn("parents.json unreadable", text)
            self.assertEqual(kw, {"alert": False}, "a routine notification, once: the next run finds no file")

    def test_what_another_cache_recorded_meanwhile_is_kept(self):
        theirs = {"newest": "13.6-1", "builds": {"13.6-1": {"file": LXC_SRC["file"], "nodes": {}}}}

        def meanwhile():
            pk.write_json(self.record, {"debian-13-standard": theirs})
            return dict(VM_SRC)
        self.src = meanwhile
        self.assertEqual(self.run_cache()[0], 0)
        self.assertEqual(self.rec()["debian-13-standard"], theirs)
        self.assertEqual(self.rec()["debian-13-genericcloud"]["newest"], VM_SRC["version"])

    def test_a_record_that_cant_be_moved_aside_posts_nothing(self):
        with open(self.record, "w", encoding="utf-8") as f:
            f.write("{truncated")
        with mock.patch.object(pk.os, "replace", side_effect=OSError("read-only")), \
                mock.patch.object(pk, "slack", return_value=True) as sl:
            out = io.StringIO()
            with mock.patch.object(sys, "stderr", out):
                self.assertEqual(pk.read_record(self.record), {})
        self.assertIn("unreadable", out.getvalue())
        sl.assert_not_called()   # stuck (no quorum): every run would post again

    def test_a_read_error_isnt_taken_for_a_corrupt_record(self):
        with open(self.record, "w", encoding="utf-8") as f:
            f.write("{}")
        with mock.patch("builtins.open", side_effect=OSError(5, "EIO")), \
                mock.patch.object(pk, "slack", return_value=True) as sl, \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(pk.read_record(self.record), {})
        sl.assert_not_called()
        self.assertEqual(glob.glob(self.record + ".bad-*"), [], "the file stays where it is")

    def test_the_cache_command_caches_every_parent(self):
        """`pvebakery cache` on the runner: every parent of the tree's recipes, VM and LXC, into --parents; the Ubuntu,
        AlmaLinux, Rocky Linux and Alpine ones too, though no enabled pipeline uses their recipes. Alpine's cloud image,
        signed over the image itself, is checked by verify_signed_image before its download-url."""
        ubuntu = dict(SOURCES["ubuntu-24.04-server-cloudimg"])
        ubuntu_ct = dict(SOURCES["ubuntu-24.04-standard"])
        ubuntu26 = dict(SOURCES["ubuntu-26.04-server-cloudimg"])
        ubuntu26_ct = dict(SOURCES["ubuntu-26.04-standard"])
        alma = dict(SOURCES["almalinux-10-genericcloud"])
        alma_ct = dict(SOURCES["almalinux-10-standard"])
        rocky = dict(SOURCES["rocky-10-genericcloud"])
        rocky_ct = dict(SOURCES["rocky-10-standard"])
        alpine = dict(SOURCES["alpine-3.25-cloudinit"])
        alpine_ct = dict(SOURCES["alpine-3.24-standard"])
        checked = []
        bakery.patch(self, "verify_signed_image",
                     lambda p, src, timeout, workdir: checked.append((p.name, src["file"])), module="upstream")
        bakery.patch(self, "resolve", lambda s: {"debian-13-genericcloud": VM_SRC, "debian-13-standard": LXC_SRC,
                                                 "ubuntu-24.04-server-cloudimg": ubuntu,
                                                 "ubuntu-24.04-standard": ubuntu_ct,
                                                 "ubuntu-26.04-server-cloudimg": ubuntu26,
                                                 "ubuntu-26.04-standard": ubuntu26_ct,
                                                 "almalinux-10-genericcloud": alma,
                                                 "almalinux-10-standard": alma_ct,
                                                 "rocky-10-genericcloud": rocky, "rocky-10-standard": rocky_ct,
                                                 "alpine-3.25-cloudinit": alpine, "alpine-3.24-standard": alpine_ct}[s])
        bakery.patch(self, "TREE", pk.TREE)   # main() sets it from --root
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            rc = pk.main(["--root", bakery.TREE, "cache", "--parents", self.record])
        self.assertEqual(rc, 0, out.getvalue() + err.getvalue())
        self.assertEqual(sorted(self.rec()), ["almalinux-10-genericcloud", "almalinux-10-standard",
                                              "alpine-3.24-standard", "alpine-3.25-cloudinit",
                                              "debian-13-genericcloud", "debian-13-standard",
                                              "rocky-10-genericcloud", "rocky-10-standard",
                                              "ubuntu-24.04-server-cloudimg", "ubuntu-24.04-standard",
                                              "ubuntu-26.04-server-cloudimg", "ubuntu-26.04-standard"])
        self.assertIn(f"--template {ubuntu26_ct['file']}", self.calls(), "Ubuntu 26.04's template through pveam's too")
        self.assertIn(f"--filename {ubuntu26['file']} --url {ubuntu26['url']} --checksum {ubuntu26['sha256']} "
                      "--checksum-algorithm sha256", self.calls())
        self.assertIn("--template ubuntu-24.04-standard_24.04-2_amd64.tar.zst", self.calls(), "through pveam's index")
        self.assertIn(f"--template {alma_ct['file']}", self.calls(), "AlmaLinux's template through pveam's index too")
        self.assertIn(f"--filename {alma['file']} --url {alma['url']} --checksum {alma['sha256']} "
                      "--checksum-algorithm sha256", self.calls())
        self.assertIn(f"--template {rocky_ct['file']}", self.calls(), "Rocky Linux's template through pveam's index")
        self.assertIn(f"--filename {rocky['file']} --url {rocky['url']} --checksum {rocky['sha256']} "
                      "--checksum-algorithm sha256", self.calls())
        self.assertIn(f"--filename {ubuntu['file']} --url {ubuntu['url']} --checksum {ubuntu['sha256']} "
                      "--checksum-algorithm sha256", self.calls(), "cached as .qcow2, fetched as the .img")
        self.assertIn(f"--template {alpine_ct['file']}", self.calls(), "Alpine's template through pveam's index")
        self.assertIn(f"--filename {alpine['file']} --url {alpine['url']} --checksum {alpine['sha512']} "
                      "--checksum-algorithm sha512", self.calls())
        self.assertEqual(set(checked), {("alpine-3.25-cloudinit", alpine["file"])},
                         "only the parent signed over its image is fetched to check")
        self.assertIn("download-url", self.calls())
        self.assertIn("/aplinfo", self.calls())


if __name__ == "__main__":
    unittest.main()
