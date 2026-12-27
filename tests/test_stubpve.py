"""stubpve's own tests: the stand-in Proxmox VE behaves the same as processes, in-process and served, keeps its state
and call log, and injects the failures the builder's tests rely on. Run: tests/run.sh, or
python3 -m unittest discover -s tests -p test_stubpve.py"""
import hashlib
import json
import os
import signal
import subprocess
import types
import unittest
from unittest import mock

import stubpve


def proc(stub, *argv, data=b""):
    """Run a stub as a process, with the stubs first on PATH → (rc, stdout, stderr) as text."""
    p = subprocess.run(list(argv), input=data, capture_output=True, env=stub.env(), timeout=60, check=False)
    return p.returncode, p.stdout.decode(), p.stderr.decode()


class Node(unittest.TestCase):
    def setUp(self):
        self.stub = stubpve.Stub.for_test(self, state={"import_dir": "/nowhere"})

    def test_a_vm_through_qm_and_the_api(self):
        rc, out, err = proc(self.stub, "qm", "create", "9001", "--name", "hello-9001", "--tags", "pvebakery-build",
                            "--scsi0", "local-zfs:0,import-from=/x/parent.qcow2")
        self.assertEqual(rc, 0, err)
        self.assertEqual(proc(self.stub, "qm", "start", "9001")[0], 0)
        rc, out, err = proc(self.stub, "pvesh", "get", "/cluster/resources", "--output-format", "json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [{"type": "qemu", "vmid": 9001, "node": "node1", "tags": "pvebakery-build",
                                            "name": "hello-9001", "status": "running"}])
        self.assertEqual(self.stub.read()["vms"]["9001"]["status"], "running")
        self.assertIn("qm start 9001\n", self.stub.calls())

    def test_this_nodes_name_is_the_stubs_not_the_hosts(self):
        stub = stubpve.Stub.for_test(self, node="node7")
        self.assertEqual(json.loads(proc(stub, "pvesh", "get", "/nodes")[1]), [{"node": "node7", "status": "online"}])
        self.assertEqual(json.loads(proc(stub, "pvesh", "get", "/cluster/status")[1]),
                         [{"type": "node", "name": "node7", "online": 1}], "in no cluster: itself alone")

    def test_the_guest_agent_runs_a_script_and_fails_on_request(self):
        proc(self.stub, "qm", "create", "9001", "--name", "hello-build", "--tags", "t", "--scsi0", "x")
        self.stub.update(fail=["build|false-step"])
        base = "/nodes/node1/qemu/9001/agent"
        for script, code in (("echo fine\n", 0), ("false-step\n", 1)):
            rc, out, err = proc(self.stub, "pvesh", "create", base + "/exec", "--command", "bash",
                                "--input-data", script)
            self.assertEqual(rc, 0, err)
            pid = json.loads(out)["pid"]
            got = json.loads(proc(self.stub, "pvesh", "get", base + "/exec-status", "--pid", str(pid))[1])
            self.assertEqual((got["exited"], got["exitcode"]), (1, code), script)
        self.assertEqual([s[1] for s in self.stub.read()["scripts"]], ["echo fine\n", "false-step\n"])

    def test_a_guest_on_another_node_isnt_answered_here(self):
        proc(self.stub, "qm", "create", "9001", "--name", "g", "--tags", "t", "--scsi0", "x")
        rc, _, err = proc(self.stub, "pvesh", "get", "/nodes/node2/qemu/9001/status/current")
        self.assertEqual(rc, 2)
        self.assertIn("nodes/node2/qemu-server/9001.conf' does not exist", err)

    def test_a_container_and_a_secret_written_into_it(self):
        rc, _, err = proc(self.stub, "pvesh", "create", "/nodes/node1/lxc", "--vmid", "9011", "--hostname", "hello-ct",
                          "--tags", "pvebakery-guest", "--ostemplate", "pvebakery:vztmpl/img-hello-ct-1.0.0-1.tar.zst",
                          "--rootfs", "local-zfs:4", "--net0", "name=eth0,bridge=vmbr0", "--description", "d",
                          "--onboot", "1", "--memory", "512", "--cores", "1")
        self.assertEqual(rc, 0, err)
        cfg = self.stub.read()["cts"]["9011"]["cfg"]
        self.assertEqual(cfg["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G")
        self.assertTrue(os.path.isfile(os.path.join(self.stub.dir, "disk-subvol-9011-disk-0", "etc", "ssh",
                                                    "ssh_host_ed25519_key")), "Proxmox's host keys")
        self.assertEqual(proc(self.stub, "pct", "exec", "9011", "--", "true")[0], 255, "pct exec needs it running")
        proc(self.stub, "pvesh", "create", "/nodes/node1/lxc/9011/status/start")
        target = "/etc/pvebakery/secrets/s.pvebakery-new"
        rc, _, err = proc(self.stub, "pct", "exec", "9011", "--", "sh", "-c", f"umask 077 && cat > '{target}'",
                          data=b"value")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.stub.read()["files"]["/etc/pvebakery/secrets/s"], "value")
        self.assertNotIn("value", self.stub.calls(), "stdin never reaches the call log")

    def test_ssh_hands_a_command_to_that_nodes_stub(self):
        proc(self.stub, "qm", "create", "9001", "--name", "g", "--tags", "t", "--scsi0", "x")
        rc, _, err = proc(self.stub, "ssh", "-o", "BatchMode=yes", "root@node2", "qm start 9001")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.stub.read()["vms"]["9001"]["status"], "running")
        self.stub.update(unreachable=["node3"])
        rc, _, err = proc(self.stub, "ssh", "root@node3", "qm start 9001")
        self.assertEqual((rc, err), (255, "ssh: connect: no route\n"))

    def test_a_file_copied_to_another_node_lands_in_its_directory(self):
        imp = os.path.join(self.stub.dir, "import_dir")
        os.makedirs(imp)
        self.stub.update(import_dir=imp)
        rc, _, err = proc(self.stub, "ssh", "root@node2", f"cat > {imp}/img.qcow2.part", data=b"IMAGE")
        self.assertEqual(rc, 0, err)
        with open(os.path.join(self.stub.dir, "nodes", "node2", "import", "img.qcow2.part"), "rb") as f:
            self.assertEqual(f.read(), b"IMAGE")
        rc, out, _ = proc(self.stub, "ssh", "root@node2", f"sha256sum {imp}/img.qcow2.part")
        self.assertEqual(out.split()[0], hashlib.sha256(b"IMAGE").hexdigest())

    def test_the_names_the_code_must_agree_on_can_change(self):
        stub = stubpve.Stub.for_test(self, state={"image_storage": "images", "import": ["a.qcow2"],
                                                  "import_dir": self.stub.dir})
        rc, out, err = proc(stub, "pvesh", "get", "/nodes/node1/storage/images/content", "--content", "import")
        self.assertEqual(rc, 0, err)
        self.assertIn({"volid": "images:import/a.qcow2"}, json.loads(out))

    def test_running_tasks_are_the_states_list(self):
        rc, out, _ = proc(self.stub, "pvesh", "get", "/nodes/node2/tasks", "--source", "active", "--typefilter",
                          "download", "--output-format", "json")
        self.assertEqual((rc, json.loads(out)), (0, []), "none by default")
        self.stub.update(tasks=[{"type": "download", "id": "parent.qcow2"}])
        rc, out, _ = proc(self.stub, "pvesh", "get", "/nodes/node1/tasks", "--output-format", "json")
        self.assertEqual(json.loads(out), [{"type": "download", "id": "parent.qcow2"}])

    def test_an_unexpected_api_call_fails_loudly(self):
        rc, _, err = proc(self.stub, "pvesh", "get", "/cluster/nothing-here")
        self.assertEqual(rc, 9)
        self.assertIn("unexpected", err)

    def test_tool_env_names(self):
        env = self.stub.tool_env()
        self.assertEqual(env["PVEBAKERY_QM"], os.path.join(self.stub.dir, "qm"))
        for k in ("PVEBAKERY_QEMU_IMG", "PVEBAKERY_LXC_USERNSEXEC", "PVEBAKERY_SYSTEMD_RUN", "PVEBAKERY_VM_AUDIT",
                  "PVEBAKERY_SSH", "PVEBAKERY_PVESH", "PVEBAKERY_PCT"):
            self.assertTrue(os.access(env[k], os.X_OK), k)
        with self.assertRaises(KeyError):
            self.stub.path("zfs")


class InProcess(unittest.TestCase):
    """The same calls through in_process(): no interpreter started, the same answers."""

    def setUp(self):
        self.stub = stubpve.Stub.for_test(self, state={"import_dir": "/nowhere"})
        self.mod = types.SimpleNamespace(subprocess=subprocess)
        self.stub.in_process(self, self.mod)

    def run_(self, *argv, **kw):
        return self.mod.subprocess.run([self.stub.path(argv[0]), *argv[1:]], capture_output=True, text=True, **kw)

    def test_same_answers_without_a_process(self):
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a process was started")):
            self.assertEqual(self.run_("qm", "create", "9001", "--name", "g", "--tags", "t", "--scsi0", "x")
                             .returncode, 0)
            self.assertEqual(self.run_("ssh", "root@node2", "qm start 9001").returncode, 0, "ssh → qm chained")
            p = self.run_("pvesh", "get", "/nodes/node1/qemu/9001/status/current")
        self.assertEqual((p.returncode, json.loads(p.stdout)), (0, {"status": "running"}))
        p = self.run_("pvesh", "get", "/cluster/nothing-here")
        self.assertEqual(p.returncode, 9)
        self.assertIn("unexpected", p.stderr)

    def test_a_hang_is_the_callers_timeout(self):
        self.run_("pvesh", "create", "/nodes/node1/lxc", "--vmid", "9011", "--hostname", "h", "--tags", "t",
                  "--ostemplate", "o", "--rootfs", "local-zfs:4", "--net0", "n", "--description", "d", "--onboot", "1",
                  "--memory", "512", "--cores", "1")
        self.run_("pvesh", "create", "/nodes/node1/lxc/9011/status/start")
        self.stub.update(hang=["sleep-forever"])
        with self.assertRaises(subprocess.TimeoutExpired):
            self.mod.subprocess.run([self.stub.path("pct"), "exec", "9011", "--", "bash"], input=b"sleep-forever\n",
                                    capture_output=True, timeout=10)

    def test_a_sigterm_to_the_caller_runs_its_handler(self):
        class Stopped(Exception):
            pass

        def handler(signum, frame):
            raise Stopped()
        old = signal.signal(signal.SIGTERM, handler)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        self.run_("qm", "create", "9001", "--name", "g", "--tags", "t", "--scsi0", "x")
        self.stub.update(sigterm_on="stop-here")
        with self.assertRaises(Stopped):
            self.run_("pvesh", "create", "/nodes/node1/qemu/9001/agent/exec", "--input-data", "stop-here\n")

    def test_anything_else_is_left_to_a_real_process(self):
        p = self.mod.subprocess.run(["sh", "-c", "echo real"], capture_output=True, text=True)
        self.assertEqual(p.stdout, "real\n")


class Cluster(unittest.TestCase):
    def setUp(self):
        self.stub = stubpve.Stub.for_test(self, kind="cluster",
                                          state={"nodes": {"node1": "online", "node2": "offline"}, "files": {}})

    def test_downloads_land_per_node_and_fail_on_request(self):
        rc, out, err = proc(self.stub, "pvesh", "create", "/nodes/node1/storage/pvebakery/download-url", "--content",
                            "import", "--filename", "p.qcow2", "--url", "https://example.com/p.qcow2")
        self.assertEqual((rc, out), (0, "TASK OK\n"), err)
        rc, out, _ = proc(self.stub, "pvesh", "get", "/nodes/node1/storage/pvebakery/content", "--content", "import")
        self.assertEqual(json.loads(out), [{"volid": "pvebakery:import/p.qcow2"}])
        self.stub.update(fail=["node1"])
        rc, _, err = proc(self.stub, "pvesh", "create", "/nodes/node1/storage/pvebakery/download-url", "--content",
                          "import", "--filename", "q.qcow2", "--url", "https://example.com/q.qcow2")
        self.assertEqual((rc, err), (255, "download failed: checksum mismatch\n"))

    def test_zfs_and_local_ssh(self):
        base = os.path.join(self.stub.dir, "base")
        env = self.stub.env()

        def run(*a):
            return subprocess.run(list(a), capture_output=True, text=True, env=env, check=False)
        self.assertEqual(run("zfs", "list", "rpool/pvebakery").returncode, 1)
        self.assertEqual(run("zfs", "create", "-o", "quota=50G", "rpool/pvebakery").returncode, 0)
        self.assertEqual(run("zfs", "create", "rpool/pvebakery/lib").returncode, 0)
        self.assertEqual(run("zfs", "list", "rpool/pvebakery").returncode, 0)
        self.assertTrue(os.path.isdir(os.path.join(base, "lib")))
        self.assertEqual(run("zfs", "get", "-H", "-o", "value", "mounted", "rpool/pvebakery/lib").stdout, "yes\n")
        self.assertEqual(run("zfs", "get", "-H", "-o", "value", "mountpoint", "rpool/pvebakery/lib").stdout,
                         base + "/lib\n")
        open(os.path.join(self.stub.dir, "unmounted"), "w").close()
        self.assertEqual(run("zfs", "get", "-H", "-o", "value", "mounted", "rpool/pvebakery/lib").stdout, "no\n")
        self.assertEqual(run("local-ssh", "-o", "BatchMode=yes", "root@node2", "echo on $STUBPVE_NODE").stdout,
                         "on node1\n")
        self.assertEqual(run("no-ssh", "root@node2", "true").returncode, 255)

    def test_served_to_a_shell_script(self):
        clients = self.stub.serve(self)
        env = self.stub.env()
        env["PATH"] = clients + os.pathsep + env["PATH"]
        with mock.patch.dict(os.environ, self.stub.stub_env()):
            p = subprocess.run(["bash", "-c", "pvesh get /nodes && systemctl is-active x; echo rc=$?"],
                               capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        first, second = p.stdout.splitlines()
        self.assertEqual(json.loads(first), [{"node": "node1", "status": "online"},
                                             {"node": "node2", "status": "offline"}])
        self.assertEqual(second, "rc=1")
        self.assertEqual(self.stub.calls(), "pvesh get /nodes\nsystemctl is-active x\n")
        self.assertFalse(os.path.exists(os.path.join(self.stub.dir, "clients", "zfs")), "served: the Python ones")


if __name__ == "__main__":
    unittest.main()
