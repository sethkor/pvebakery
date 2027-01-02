"""A same-identity container launch template on the stub cluster: hello-ct's CT 9011 on node2, made from the image in
pvebakery:vztmpl through the cluster API, its host key and secret written into the stopped root filesystem as its mapped
root (the stub's lxc-usernsexec really runs the writer on a temporary tree), driven by pct exec over the nodes' SSH,
HA and replication last; then each new image swapped in as a new root filesystem with the same identity, the old one
kept for rollback, and put back when the new one fails; and a swap cut off at each point, put right by the next run."""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _lxc import Lxc
from bakery import LOCAL, NOW, OTHER, pk


class RefreshLxc(Lxc, bakery.RefreshBase):

    def setUp(self):
        super().setUp()
        self.lxc_setUp()
        self.node(nodes={LOCAL: "online", OTHER: "online", "node3": "online"})
        keygen = shutil.which("ssh-keygen")   # a container's host key is made with it, as on a node
        self.assertIsNotNone(keygen, "ssh-keygen isn't on PATH (Debian: openssh-client); these tests need it")
        self.patch("SSH_KEYGEN", keygen)
        self.node(cgroup_dir=os.path.join(self.d, "cgroups"))   # a size set while it runs is read back there
        self.patch("CGROUP_DIR", os.path.join(self.d, "cgroups"))
        self.patch("TREE", bakery.TREE)   # launch hooks: the fixture tree's launch-hooks/
        self.tree["launch-templates"]["hello-ct"].update(ha=True, replicate=True)
        # Proxmox's default hostname, <name>-<vmid>: the stub then fails a guest's scripts by its VMID ("9011|…")
        self.tree["launch-templates"]["hello-ct"].pop("hostname")
        self.enable("hello-ct")

    def ct(self, v=9011):
        return self.node()["cts"].get(str(v))

    def rootfs(self, *rel, v=9011):
        return os.path.join(self.d, f"disk-subvol-{v}-disk-0", *rel)

    def refresh(self, force=False):
        out = io.StringIO()
        with redirect_stdout(out):
            fails = pk.refresh_all(self.tree, NOW, ("hello-ct",) if force else (), force=force)
        return fails, out.getvalue()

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
            except BaseException:   # noqa: BLE001 (the child ends below, whatever happened)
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

    def failing(self, match, times=1):
        """pvebakery's subprocess.run fails (exit 255, as pvesh does) the next <times> calls whose argv has <match>."""
        real = pk.subprocess.run
        left = [times]

        def run(argv, *a, **kw):
            if left[0] and match in " ".join(map(str, argv)):
                left[0] -= 1
                err = "unable to apply: planted failure"
                if kw.get("check"):
                    raise subprocess.CalledProcessError(255, argv, "", err)
                return subprocess.CompletedProcess(argv, 255, "" if kw.get("text") else b"",
                                                   err if kw.get("text") else err.encode())
            return real(argv, *a, **kw)
        p = mock.patch.object(pk.subprocess, "run", run)
        p.start()
        self.addCleanup(p.stop)

    def test_template_drift_on_a_container_leaves_its_hostname_and_extra_settings_alone(self):
        # a container keeps the hostname it was given and settings the template doesn't name (firewall=1)
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        c = st["cts"]["9011"]["cfg"]
        c.update(hostname="hello-ct", net0=c["net0"] + ",firewall=1,type=veth")
        self.node(st)
        posts = len(self.posts)
        fails, out = self.refresh()
        self.assertEqual((fails, len(self.posts)), (0, posts), out)
        self.assertNotIn("drift", out)
        self.tree["launch-templates"]["hello-ct"].update(memoryMiB=1024)
        self.tree["launch-templates"]["hello-ct"]["network"] = dict(
            self.tree["launch-templates"]["hello-ct"]["network"], vlan=200)
        fails, out = self.refresh()
        self.assertIn("hello-ct: up to date on img-hello-ct-1.0.0-1.tar.zst; template drift: memoryMiB 512 → 1024, "
                      "network.vlan none → 200", out)
        self.assertIn(":warning: guest hello-ct: CT 9011 is on its target image", self.posts[-1][1])
        self.assertIn("`pvebakery refresh hello-ct` applies them now with a swap onto the same image",
                      self.posts[-1][1])
        st = self.node()
        del st["cts"]["9011"]["cfg"]["cores"]   # no cores line: every host core, not 1
        self.node(st)
        self.assertIn("template drift: cores none → 1, memoryMiB", self.refresh()[1])
        self.assertEqual(self.ct()["cfg"]["memory"], 512, "nothing changed by itself")

    def test_a_forced_refresh_swaps_a_drifted_container_keeping_its_other_settings(self):
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        c = st["cts"]["9011"]["cfg"]
        c["net0"] += ",firewall=1,type=veth"
        self.node(st)
        disk = self.ct()["cfg"]["rootfs"].split(",")[0]
        lt = self.tree["launch-templates"]["hello-ct"]
        lt.update(memoryMiB=1024)
        lt["network"] = dict(lt["network"], vlan=200)
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 0, out)
        self.assertIn("swapped onto the same image to apply them", out)
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["memory"], cfg["net0"]),
                         ("1024", "name=eth0,bridge=vmbr0,hwaddr=00:00:5E:00:53:11,ip=dhcp,firewall=1,type=veth,tag=200"))
        self.assertEqual(cfg["hostname"], "hello-ct-9011", "never touched")
        self.assertNotEqual(cfg["rootfs"].split(",")[0], disk, "a new root filesystem from the same image")
        self.assertEqual(cfg["unused0"].split(",")[0], disk, "the old one kept for rollback")
        self.assertIn("memoryMiB 512 → 1024, network.vlan none → 200 applied", self.posts[-1][1])

    def test_a_forced_container_swap_that_fails_puts_its_config_back(self):
        self.assertEqual(self.run_it()[0], 0)
        lt = self.tree["launch-templates"]["hello-ct"]
        lt.update(memoryMiB=1024, network=dict(lt["network"], vlan=200))   # memory alone would be set with no swap
        self.node(fail=["9011|ssh-keygen -yf"])
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 1, out)
        cfg = self.ct()["cfg"]
        self.assertEqual((str(cfg["memory"]), self.ct()["status"]), ("512", "running"), "back as it was")
        self.assertNotIn("hello-ct", pk.load_json(pk.holds_path()), "never held")

    def set_with_rootfs(self, disk):
        """The one config call that swapped in root filesystem <disk>, as its arguments."""
        line, = [x for x in self.calls().splitlines() if f"--rootfs local-zfs:subvol-9011-disk-{disk}," in x]
        return line

    def test_a_data_volumes_mount_path_is_drift_and_moves_with_the_root_filesystem(self):
        # a data volume's mount path changed in the template, as when an image moves its state
        self.assertEqual(self.run_it()[0], 0)
        self.tree["launch-templates"]["hello-ct"]["dataVolume"]["mountPoint"] = "/srv/state"
        fails, out = self.refresh()
        self.assertIn("template drift: dataVolume.mountPoint /srv/data → /srv/state", out)
        self.assertEqual(self.ct()["cfg"]["mp1"], "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G",
                         "nothing changed by itself")
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.ct()["cfg"]["mp1"], "local-zfs:subvol-9011-disk-1,mp=/srv/state,backup=0,size=1G",
                         "the same volume and settings, only its path")
        self.assertIn("--mp1 local-zfs:subvol-9011-disk-1,mp=/srv/state,backup=0,size=1G", self.set_with_rootfs(2),
                      "set in the same config call as the root filesystem swap")
        self.assertTrue(any("mountpoint -q '/srv/state'" in sc for _, sc in self.node()["scripts"]),
                        "the new path checked before the hook and health check")
        self.assertEqual(self.node()["vols"][OTHER].count("subvol-9011-disk-1"), 1, "no new volume")
        self.assertIn("dataVolume.mountPoint /srv/data → /srv/state applied", self.posts[-1][1])
        self.assertNotIn("drift", self.refresh()[1], "applied: no drift left")

    def test_a_new_image_moves_the_mount_path_with_it_and_a_failed_check_puts_both_back(self):
        self.assertEqual(self.run_it()[0], 0)
        self.tree["launch-templates"]["hello-ct"]["dataVolume"]["mountPoint"] = "/srv/state"
        self.node(fail=["9011|ssh-keygen -yf"])   # the new root filesystem's health check fails
        rc, out = self.run_it()   # build 2 refreshes onto it, the path with it
        self.assertEqual(rc, 0, "the image is published either way")
        self.assertIn("guest hello-ct not refreshed (health check)", self.posts[-1][1])
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["rootfs"].split(",")[0], cfg["mp1"], self.ct()["status"]),
                         ("local-zfs:subvol-9011-disk-0",
                          "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G", "running"),
                         "the old root filesystem and the old path, together")
        self.assertIn("--mp1 local-zfs:subvol-9011-disk-1,mp=/srv/state,", self.set_with_rootfs(2))
        self.assertIn("--mp1 local-zfs:subvol-9011-disk-1,mp=/srv/data,", self.set_with_rootfs(0),
                      "put back in the same call as the old root filesystem")
        self.node(fail=[])
        fails, out = self.refresh(force=True)   # held since: asked for by name, it tries again
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.ct()["cfg"]["mp1"], "local-zfs:subvol-9011-disk-1,mp=/srv/state,backup=0,size=1G")

    def test_a_stray_unused_line_naming_mp1s_volume_is_never_offered_for_freeing(self):
        # if Proxmox ever left the old mp1 line's volume as an unusedN after a path change
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["cts"]["9011"]["cfg"]["unused1"] = "local-zfs:subvol-9011-disk-1"
        self.node(st)
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        text = self.posts[-1][1]
        self.assertIn("unused1 local-zfs:subvol-9011-disk-1 (also its mp1): a volume it still uses", text)
        self.assertIn("Never free it", text)
        self.assertNotIn("Free or keep it by hand", text)
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G", "nothing swapped")
        self.assertIn("subvol-9011-disk-1", self.node()["vols"][OTHER], "nothing freed")

    def test_a_new_image_swap_whose_config_cant_be_read_again_isnt_stopped_with_a_data_volume(self):
        # without the drift the mount path wouldn't move, and the check would put it back
        self.assertEqual(self.run_it()[0], 0)
        before = len(self.calls())
        with mock.patch.object(pk, "drift_config", side_effect=ValueError("bad")):   # only the swap's read
            self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        self.assertNotIn("/lxc/9011/status/shutdown", self.calls()[before:], "not stopped")
        self.assertIn("guest hello-ct not refreshed (drift)", self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]),
                         ("local-zfs:subvol-9011-disk-0,size=4G", "running"), "it runs as before")
        self.assertNotIn("subvol-9011-disk-2", self.node()["vols"][OTHER], "nothing made")

    def test_mount_path_drift_reads_only_a_containers_mp1(self):
        lt = self.tree["launch-templates"]["hello-ct"]
        lt.pop("swapMiB")   # no swap line in cfg below: only the mount path is compared
        g = pk.CtGuest(lt, 9011, None)
        cfg = {"cores": lt["cores"], "memory": lt["memoryMiB"], "net0": g.net(),
               "mp1": "local-zfs:subvol-9011-disk-1,backup=0,mp=/srv/old,size=1G"}
        self.assertEqual(pk.template_drift(lt, g, cfg, True), [("dataVolume.mountPoint", "/srv/old", "/srv/data")])
        new, old, _ = pk.drift_config(lt, g, cfg, True)
        self.assertEqual((new, old), ({"mp1": "local-zfs:subvol-9011-disk-1,backup=0,mp=/srv/data,size=1G"},
                                      {"mp1": cfg["mp1"]}), "only mp= changes, in place; the old line to put back")
        self.assertEqual(pk.template_drift(lt, g, dict(cfg, mp1=cfg["mp1"].replace("/srv/old", "/srv/data")), True), [])
        self.assertEqual(pk.template_drift(lt, g, {k: v for k, v in cfg.items() if k != "mp1"}, True), [],
                         "no mp1 to compare: nothing to drift")
        self.assertEqual(pk.template_drift(dict(lt, dataVolume=None), g, cfg, True), [], "no dataVolume: nothing")
        self.assertEqual(pk.mp_with("local-zfs:subvol-1-disk-1,backup=0", "mp", "/x"),
                         "local-zfs:subvol-1-disk-1,mp=/x,backup=0", "no mp= yet: added after the volume")

    MP1 = "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup={},size=1G"

    def backup(self, on):
        self.tree["launch-templates"]["hello-ct"]["dataVolume"]["backup"] = on

    def test_a_new_containers_data_volume_is_in_backups_only_when_the_template_says(self):
        self.backup(True)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.ct()["cfg"]["mp1"], self.MP1.format(1))
        self.assertNotIn("drift", self.refresh()[1])

    def test_a_new_containers_data_volume_with_backup_false_is_left_out(self):
        self.backup(False)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.ct()["cfg"]["mp1"], self.MP1.format(0))
        self.assertNotIn("drift", self.refresh()[1])

    def test_an_existing_data_volume_follows_the_templates_backup_both_ways(self):
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["cts"]["9011"]["cfg"]["mp1"] += ",mountoptions=noatime"   # set by hand: kept
        self.node(st)
        line, was, disk = self.MP1 + ",mountoptions=noatime", 0, 2
        for on, text in ((True, "false → true"), (False, "true → false")):
            self.backup(on)
            fails, out = self.refresh()
            self.assertEqual(fails, 0, out)
            self.assertIn(f"template drift: dataVolume.backup {text}", out)
            self.assertEqual(self.ct()["cfg"]["mp1"], line.format(was), "nothing changed by itself")
            fails, out = self.refresh(force=True)
            self.assertEqual(fails, 0, out)
            was = int(on)
            self.assertEqual(self.ct()["cfg"]["mp1"], line.format(was), "only its backup=")
            self.assertIn(f"--mp1 {line.format(was)}", self.set_with_rootfs(disk), "with the root filesystem's swap")
            self.assertEqual(self.node()["vols"][OTHER].count("subvol-9011-disk-1"), 1, "the same volume, no new one")
            self.assertIn(f"dataVolume.backup {text} applied", self.posts[-1][1])
            disk += 1
            before = len(self.calls())
            self.assertNotIn("drift", self.refresh()[1], "applied: no drift left")
            self.refresh(force=True)
            self.assertNotIn("--mp1", self.calls()[before:], "unchanged: not written")

    def test_a_new_image_applies_the_templates_backup(self):
        self.assertEqual(self.run_it()[0], 0)
        self.backup(True)
        self.assertEqual(self.run_it()[0], 0)   # build 2 refreshes onto it
        self.assertEqual(self.ct()["cfg"]["mp1"], self.MP1.format(1))

    def test_a_refused_backup_change_leaves_the_container_as_it_was_and_is_tried_again(self):
        self.assertEqual(self.run_it()[0], 0)
        rootfs = self.ct()["cfg"]["rootfs"]
        self.backup(True)
        self.failing("backup=1")   # the swap's one config call, as when a backup holds the lock
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 1, out)
        c = self.ct()
        self.assertEqual((c["cfg"]["mp1"], c["cfg"]["rootfs"], c["status"]), (self.MP1.format(0), rootfs, "running"))
        self.assertIn("guest hello-ct not refreshed", self.posts[-1][1])
        self.assertIn("subvol-9011-disk-1", self.node()["vols"][OTHER], "the data volume is still there")
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 0, out)
        self.assertEqual(self.ct()["cfg"]["mp1"], self.MP1.format(1))

    def test_backup_drift_is_only_the_templates_own_setting(self):
        lt = self.tree["launch-templates"]["hello-ct"]
        lt.pop("swapMiB")
        g = pk.CtGuest(lt, 9011, None)

        def drift(line, **backup):
            cfg = {"cores": lt["cores"], "memory": lt["memoryMiB"], "net0": g.net(), "mp1": line}
            t = dict(lt, dataVolume={"sizeGiB": 1, "mountPoint": "/srv/data", **backup})
            new, old, rows = pk.drift_config(t, g, cfg, True)
            self.assertEqual(old, {"mp1": line} if new else {})
            return new.get("mp1"), [f for f, _, _ in rows]
        vol = "local-zfs:subvol-9011-disk-1"
        self.assertEqual(drift(f"{vol},mp=/srv/data,backup=1"), (None, []), "left out: one set by hand stays")
        self.assertEqual(drift(f"{vol},mp=/srv/data", backup=False), (None, []), "no backup=: left out already")
        self.assertEqual(drift(f"{vol},mp=/srv/data", backup=True),
                         (f"{vol},backup=1,mp=/srv/data", ["dataVolume.backup"]))
        self.assertEqual(drift(f"{vol},mp=/srv/data,backup=yes", backup=True), (None, []), "Proxmox's other spellings")
        self.assertEqual(drift(f"{vol},mp=/srv/old,backup=0,size=1G", backup=True),
                         (f"{vol},mp=/srv/data,backup=1,size=1G", ["dataVolume.mountPoint", "dataVolume.backup"]),
                         "both on the one line")

    def test_a_containers_swap_is_its_templates_and_drifts_only_when_set(self):
        # swapMiB left out: Proxmox's default and never a drift
        self.tree["launch-templates"]["hello-ct"].pop("swapMiB")
        self.assertEqual(self.run_it()[0], 0)
        self.assertNotIn("--swap", self.calls(), "no swapMiB: Proxmox's default")
        self.assertNotIn("swap", self.ct()["cfg"])
        self.assertNotIn("drift", self.refresh()[1])
        self.tree["launch-templates"]["hello-ct"]["swapMiB"] = 0
        fails, out = self.refresh()
        self.assertIn("template drift: swapMiB 512 → 0", out, "no swap line is Proxmox's 512")
        self.assertNotIn("swap", self.ct()["cfg"], "nothing changed by itself")
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 0, out)
        self.assertIn("swapMiB 512 → 0: set while it runs", out)
        self.assertEqual(self.ct()["cfg"]["swap"], "0")
        self.assertIn("swapMiB 512 → 0 applied", self.posts[-1][1])
        self.assertNotIn("drift", self.refresh()[1], "applied: no drift left")

    def test_a_container_with_a_cpu_weight_is_launched_with_it(self):
        self.tree["launch-templates"]["hello-ct"]["cpuUnits"] = 50
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ct()["cfg"]["cpuunits"], 50)
        self.assertNotIn("drift", self.refresh()[1])

    def test_a_container_with_swapmib_is_launched_with_it(self):
        self.tree["launch-templates"]["hello-ct"]["swapMiB"] = 0
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), r"pvesh create /nodes/node2/lxc --vmid 9011 .*--memory \d+ --swap 0 ")
        self.assertEqual(self.ct()["cfg"]["swap"], 0)
        self.assertNotIn("drift", self.refresh()[1])

    def test_a_container_with_a_hostname_is_launched_under_it(self):
        self.tree["launch-templates"]["hello-ct"]["hostname"] = "hello"
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.ct()["status"], self.ct()["cfg"]["hostname"]), ("running", "hello"),
                         f"the template's hostname, not hello-ct-9011\n{out}")

    def test_a_container_is_launched_with_its_identity_then_ha_and_replication(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.ct()
        self.assertEqual((c["status"], c["node"], c["image"]),
                         ("running", OTHER, "pvebakery:vztmpl/img-hello-ct-1.0.0-1.tar.zst"))
        cfg = c["cfg"]
        self.assertEqual((cfg["tags"], cfg["hostname"], cfg["onboot"]),
                         ("pvebakery-guest;lt-hello-ct", "hello-ct-9011", "1"))
        self.assertEqual(cfg["net0"], "name=eth0,bridge=vmbr0,hwaddr=00:00:5E:00:53:11,ip=dhcp", "its fixed MAC")
        self.assertEqual(cfg["mp1"], "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G",
                         "the data volume, out of vzdump")
        self.assertEqual(cfg["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G", "the recipe's rootDiskGiB")
        self.assertEqual(cfg["description"], "pvebakery-image: img-hello-ct-1.0.0-1")
        calls = self.calls()
        self.assertRegex(calls, r"pvesh create /nodes/node2/lxc --vmid 9011 .*--unprivileged 1 --features nesting=1 "
                                r".*--onboot 0 --start 0")
        # the host key: made once in the secrets directory, the only one in the container, root-only
        with open(os.path.join(self.secrets, "hello-ct-ssh-host-ed25519")) as f:
            key = f.read()
        with open(os.path.join(self.secrets, "hello-ct-ssh-host-ed25519.pub")) as f:
            pub = f.read().split()[:2]
        with open(self.rootfs("etc", "ssh", "ssh_host_ed25519_key")) as f:
            self.assertEqual(f.read(), key)
        with open(self.rootfs("etc", "ssh", "ssh_host_ed25519_key.pub")) as f:
            self.assertEqual(f.read().split(), pub + ["root@hello-ct-9011"])
        self.assertEqual(sorted(os.listdir(self.rootfs("etc", "ssh"))),
                         ["ssh_host_ed25519_key", "ssh_host_ed25519_key.pub", "sshd_config.d"],
                         "Proxmox's rsa and ecdsa keys gone")
        with open(self.rootfs("etc", "ssh", "sshd_config.d", "pvebakery-host-key.conf")) as f:   # the only one
            self.assertEqual(f.read(), "HostKey /etc/ssh/ssh_host_ed25519_key\n")
        mode = lambda *rel: oct(os.stat(self.rootfs(*rel)).st_mode & 0o777)
        self.assertEqual((mode("etc", "ssh", "ssh_host_ed25519_key"), mode("etc", "ssh", "ssh_host_ed25519_key.pub")),
                         ("0o600", "0o644"))
        with open(self.rootfs("etc", "pvebakery", "secrets", "hello-ct-test-secret")) as f:
            self.assertEqual(f.read(), "s3cr3t-test-value\n")
        self.assertEqual((mode("etc", "pvebakery", "secrets"),
                          mode("etc", "pvebakery", "secrets", "hello-ct-test-secret")), ("0o700", "0o600"))
        # written as the mapped root, on node2, before the first start; the secret and key only ever on stdin
        lines = calls.splitlines()
        first_write = next(i for i, x in enumerate(lines) if x.startswith("lxc-usernsexec"))
        start = next(i for i, x in enumerate(lines) if "/lxc/9011/status/start" in x)
        self.assertLess(first_write, start, "the identity goes in before the first start")
        # the image's cron and shadow files back over pct create's, into its root filesystem, before then too
        self.assertIn([self.rootfs(), ["./etc/crontab", "./etc/cron.d/e2scrub_all", "./etc/shadow"]],
                      self.node()["cron_restored"])
        cron = next(i for i, x in enumerate(lines) if "--no-recursion" in x and self.rootfs() in x)
        self.assertLess(cron, start)
        self.assertIn("root@node2 <script>\nlxc-usernsexec -m u:0:100000:65536 -m g:0:100000:65536 -- /bin/sh -c "
                      "<script> sh " + self.rootfs() + " /etc/pvebakery/secrets write hello-ct-test-secret 600", calls)
        for secret in ("s3cr3t-test-value", key.splitlines()[1]):
            self.assertNotIn(secret, calls)
            self.assertNotIn(secret, out)
            self.assertFalse(any(secret in t for _, t in self.posts))
        # started, data volume, health check, all through pct exec on node2; then HA and replication
        self.assertIn("root@node2 pct exec 9011 -- /usr/bin/env", calls)
        scripts = [sc for n, sc in self.node()["scripts"] if n == "hello-ct-9011"]
        self.assertIn("systemctl is-system-running --wait", scripts[0])
        self.assertIn("mountpoint -q '/srv/data'", scripts[1])
        self.assertIn("date -u +%Y-%m-%dT%H:%M:%SZ > '/srv/data/.pvebakery-created'", scripts[1], "written once, UTC")
        self.assertIn("ssh-keygen -yf /etc/ssh/ssh_host_ed25519_key", scripts[2], "the health check")
        self.assertEqual(self.node()["ha"], {"ct:9011": "started"})
        self.assertEqual(sorted(j["target"] for j in self.node()["repl"]), sorted([LOCAL, "node3"]),
                         "to both other nodes")
        self.assertLess(start, next(i for i, x in enumerate(lines) if "/cluster/ha/resources --sid ct:9011" in x))
        self.assertEqual(self.guests()["hello-ct"]["active"], 9011)
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")
        self.assertIn("hello-ct created: CT 9011 runs img-hello-ct-1.0.0-1.tar.zst", self.posts[-1][1])
        self.assertFalse(self.posts[-1][0])

    def key(self, v=9011, disk=0):
        with open(os.path.join(self.d, f"disk-subvol-{v}-disk-{disk}", "etc", "ssh", "ssh_host_ed25519_key")) as f:
            return f.read()

    def assert_swapped(self, disk, unused, image, on=OTHER):
        cfg = self.ct()["cfg"]
        self.assertEqual(self.ct()["status"], "running")
        self.assertEqual((cfg["rootfs"], cfg.get("unused0")),
                         (f"local-zfs:subvol-9011-disk-{disk},size=4G", f"local-zfs:subvol-9011-disk-{unused}"))
        self.assertEqual(cfg["description"], f"pvebakery-image: {image}\npvebakery-rollback: "
                                             f"local-zfs:subvol-9011-disk-{unused} on {on}")
        self.assertEqual((cfg["net0"], cfg["mp1"], cfg["hostname"], cfg["tags"]),
                         ("name=eth0,bridge=vmbr0,hwaddr=00:00:5E:00:53:11,ip=dhcp",
                          "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G", "hello-ct-9011",
                          "pvebakery-guest;lt-hello-ct"), "the same identity and data volume")
        self.assertEqual(self.node()["ha"], {"ct:9011": "started"})
        self.assertEqual(len(self.node()["repl"]), 2, "the same replication jobs")
        new = os.path.join(self.d, f"disk-subvol-9011-disk-{disk}")
        with open(os.path.join(new, "etc", "stubpve-image")) as f:
            self.assertEqual(f.read(), image + ".tar.zst", "extracted from the new image")
        with open(os.path.join(new, "etc", "ssh", "sshd_config.d", "pvebakery-host-key.conf")) as f:
            self.assertEqual(f.read(), "HostKey /etc/ssh/ssh_host_ed25519_key\n")
        with open(os.path.join(new, "etc", "pvebakery", "secrets", "hello-ct-test-secret")) as f:
            self.assertEqual(f.read(), "s3cr3t-test-value\n")

    def ct_token(self):
        """hello-ct also given the secret ct-token (not one its pipeline's testSecrets need); returns the file."""
        path = os.path.join(self.secrets, "ct-token")
        with open(path, "w", encoding="utf-8") as f:
            f.write("ct-s3cr3t")
        self.tree["launch-templates"]["hello-ct"]["secrets"] = ["hello-ct-test-secret", "ct-token"]
        return path

    def assert_ct_secret_failure(self):
        alerts = [t for a, t in self.posts if a and "guest hello-ct not refreshed (secrets)" in t]
        self.assertEqual(len(alerts), 1, self.posts)
        self.assertIn("hello-ct: secret ct-token: ", alerts[0])
        self.assertIn("not read (FileNotFoundError); nothing changed", alerts[0])
        self.assertNotIn("hello-ct", self.holds(), "never held")

    def test_a_changed_secret_swaps_a_container_by_name_and_is_recorded(self):
        path = self.ct_token()
        self.assertEqual(self.run_it()[0], 0)
        key = pk.fingerprint_key(make=False)
        self.assertEqual(self.guests()["hello-ct"]["secrets"]["ct-token"],
                         pk.fingerprint(key, "hello-ct", "ct-token", "ct-s3cr3t"))
        before = len(self.calls())
        self.assertIn("no template drift and no secret changed, nothing to apply", self.refresh(force=True)[1])
        self.assertNotIn("/lxc/9011/status/shutdown", self.calls()[before:])
        with open(path, "w", encoding="utf-8") as f:
            f.write("ct-rotated")
        fails, out = self.refresh(force=True)
        self.assertEqual(fails, 0, out)
        self.assertIn("/lxc/9011/status/shutdown", self.calls()[before:])
        self.assertIn("secret ct-token changed: applied", self.posts[-1][1])
        vol = self.ct()["cfg"]["rootfs"].split(",")[0].split(":")[1]   # the new root filesystem
        with open(os.path.join(self.d, f"disk-{vol}", "etc", "pvebakery", "secrets", "ct-token")) as f:
            self.assertEqual(f.read(), "ct-rotated", "the new root filesystem has the new value")
        self.assertEqual(self.guests()["hello-ct"]["secrets"]["ct-token"],
                         pk.fingerprint(key, "hello-ct", "ct-token", "ct-rotated"))
        self.assertNotIn("ct-rotated", out + "".join(t for _, t in self.posts))

    def test_a_file_directly_under_the_root_is_written(self):
        # https://github.com/sethkor/pvebakery/issues/316: "resolves outside the container's tree", every time
        self.tree["launch-templates"]["hello-ct"].setdefault("files", []).append({"path": "/motd", "content": "hi\n"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.ct() or {}).get("status"), "running", self.posts[-1][1])
        with open(self.rootfs("motd"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "hi\n")
        self.assertEqual(oct(os.stat(self.rootfs("motd")).st_mode & 0o777), "0o644")

    def test_a_swap_keeps_the_root_filesystems_own_options(self):
        # https://github.com/sethkor/pvebakery/issues/316: set by hand, dropped by each refresh
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["cts"]["9011"]["cfg"]["rootfs"] = "local-zfs:subvol-9011-disk-0,mountoptions=noatime;discard,size=4G,acl=1"
        self.node(st)
        self.assertEqual(self.run_it()[0], 0)
        kept = "local-zfs:subvol-9011-disk-2,size=4G,mountoptions=noatime;discard,acl=1"
        self.assertEqual(self.ct()["cfg"]["rootfs"], kept, "the new one has them")
        self.assertEqual(self.ct()["cfg"]["unused0"], "local-zfs:subvol-9011-disk-0", "a volume alone")
        self.node(fail=["9011|ssh-keygen -yf"])   # build 3's health check fails: put back
        self.assertEqual(self.run_it()[0], 0)
        self.assertIn("guest hello-ct not refreshed (health check)", self.posts[-1][1])
        self.assertEqual(self.ct()["cfg"]["rootfs"], kept, "and the old one again")

    def test_a_put_back_gives_the_old_root_filesystem_its_own_size(self):
        # https://github.com/sethkor/pvebakery/issues/335: it got the new one's, so the config said it was bigger
        self.assertEqual(self.run_it()[0], 0)
        self.tree["launch-templates"]["hello-ct"]["rootDiskGiB"] = 8
        self.node(fail=["9011|ssh-keygen -yf"])   # build 2's health check fails: put back
        self.assertEqual(self.run_it()[0], 0)
        self.assertIn("guest hello-ct not refreshed (health check)", self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["cfg"]["unused0"]),
                         ("local-zfs:subvol-9011-disk-0,size=4G", "local-zfs:subvol-9011-disk-2"))
        self.node(fail=[])
        self.tree["launch-templates"]["hello-ct"]["pin"] = "img-hello-ct-1.0.0-1.tar.zst"   # the image it runs
        self.assertIn("CT 9011's root disk is 4 GiB, smaller than its launch template's rootDiskGiB (8)",
                      self.refresh()[1])

    def test_a_put_back_adds_no_size_the_old_line_didnt_have(self):
        self.assertEqual(self.run_it()[0], 0)
        st = self.node()
        st["cts"]["9011"]["cfg"]["rootfs"] = "local-zfs:subvol-9011-disk-0,acl=1"
        self.node(st)
        self.node(fail=["9011|ssh-keygen -yf"])
        self.assertEqual(self.run_it()[0], 0)
        self.assertIn("guest hello-ct not refreshed (health check)", self.posts[-1][1])
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,acl=1")

    def test_a_root_filesystem_smaller_than_the_templates_is_warned_and_only_warned(self):
        self.assertEqual(self.run_it()[0], 0)
        self.tree["launch-templates"]["hello-ct"]["rootDiskGiB"] = 8
        posts, was = len(self.posts), self.ct()["cfg"]
        out = self.refresh()[1] + self.refresh(force=True)[1]
        self.assertIn("CT 9011's root disk is 4 GiB, smaller than its launch template's rootDiskGiB (8)", out)
        self.assertEqual([a for a, _ in self.posts[posts:]], [True], self.posts[posts:])
        self.assertEqual(self.ct()["cfg"], was, "not swapped, not resized, by name neither")

    def test_a_missing_secret_fails_a_container_launch_before_it_is_created(self):
        os.remove(self.ct_token())
        self.run_it()
        self.assert_ct_secret_failure()
        self.assertIsNone(self.ct(), "nothing created, so nothing left parked")
        self.assertNotIn("pvesh create /nodes/node2/lxc --vmid", self.calls())

    def test_a_missing_secret_fails_a_container_swap_before_its_marker_and_new_root_filesystem(self):
        path = self.ct_token()
        self.assertEqual(self.run_it()[0], 0)
        with open(self.rootfs("etc", "pvebakery", "secrets", "ct-token")) as f:
            self.assertEqual(f.read(), "ct-s3cr3t", "written from the value read up front")
        os.remove(path)
        before = len(self.calls())
        self.run_it()
        self.assert_ct_secret_failure()
        self.assertEqual((self.ct()["status"], self.ct()["cfg"]["rootfs"]),
                         ("running", "local-zfs:subvol-9011-disk-0,size=4G"), "untouched")
        self.assertNotIn("subvol-9011-disk-2", self.calls()[before:], "no new root filesystem")
        self.assertNotIn("/lxc/9011/status/shutdown", self.calls()[before:])
        self.assertNotIn("swap", self.guests()["hello-ct"])
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")

    def test_a_new_image_swaps_the_root_filesystem_with_the_same_identity(self):
        self.run_it()
        key = self.key()
        self.assertEqual(self.run_it()[0], 0)   # build 2 refreshes its recipe's guest: the swap
        self.assert_swapped(2, 0, "img-hello-ct-1.0.0-2")
        self.assertEqual(self.key(disk=2), key, "the same host key")
        self.assertEqual(self.calls().count("\npvesh create /nodes/node2/lxc --vmid"), 1, "never recreated")
        self.assertEqual(self.node()["allocs"], [[OTHER, "subvol-9011-disk-2", "4G"]])
        self.assertEqual(self.node()["extracted"],
                         [[OTHER, "img-hello-ct-1.0.0-2.tar.zst", "disk-subvol-9011-disk-2"]])
        self.assertEqual([r for r, _ in self.node()["cron_restored"] if "subvol-9011-" in r], [self.rootfs()],
                         "only at its create: a swap extracts the image itself, so nothing to write back")
        # everything written while the old one still ran; the swap only once it was down
        lines = self.calls().splitlines()
        down = max(i for i, x in enumerate(lines) if "/lxc/9011/status/shutdown" in x)
        self.assertLess(max(i for i, x in enumerate(lines)
                            if "disk-subvol-9011-disk-2 /etc/pvebakery/secrets write" in x),
                        down)
        self.assertLess(down, next(i for i, x in enumerate(lines) if "--rootfs local-zfs:subvol-9011-disk-2" in x))
        g = self.guests()["hello-ct"]
        self.assertEqual((g["image"], g["previous"]),
                         ("img-hello-ct-1.0.0-2.tar.zst",
                          {"vmid": 9011, "image": "img-hello-ct-1.0.0-1.tar.zst",
                           "disk": "local-zfs:subvol-9011-disk-0", "node": OTHER}))
        alert, text = self.posts[-1]
        self.assertFalse(alert)
        self.assertRegex(text, r"hello-ct refreshed: CT 9011 runs img-hello-ct-1\.0\.0-2\.tar\.zst \(was "
                               r"img-hello-ct-1\.0\.0-1\.tar\.zst\), \d+ s down \(\d+ s of it the shutdown\); "
                               r"local-zfs:subvol-9011-disk-0 kept as unused0 for rollback$")
        for secret in ("s3cr3t-test-value", key.splitlines()[1]):
            self.assertNotIn(secret, self.calls())
        # build 3: the rollback build 2 parked (disk-0) is freed before its own swap; one rollback at a time
        self.assertEqual(self.run_it()[0], 0)
        self.assert_swapped(3, 2, "img-hello-ct-1.0.0-3")
        self.assertEqual(self.key(disk=3), key)
        self.assertEqual(self.node()["vols"][OTHER], ["subvol-9011-disk-1", "subvol-9011-disk-2", "subvol-9011-disk-3"],
                         "mp1, the rollback and the root filesystem: nothing else left")
        self.assertFalse(os.path.exists(os.path.join(self.d, "disk-subvol-9011-disk-0")))
        self.assertEqual(self.node()["freed"], [[OTHER, "local-zfs:subvol-9011-disk-0"]])
        self.assertNotIn("--delete", self.calls(), "its line replaced by the swap, never deleted while it runs")
        lines = self.calls().splitlines()
        self.assertLess(next(i for i, x in enumerate(lines) if "pvesm free local-zfs:subvol-9011-disk-0" in x),
                        max(i for i, x in enumerate(lines) if "/lxc/9011/status/shutdown" in x), "before the stop")
        # its journal first, named by the image guests.json recorded for it, not by the guest's note
        exports = [j[1:] for j in self.node().get("journals", []) if j[0] == "--export-journal"]
        self.assertEqual(exports, [["local-zfs:subvol-9011-disk-0", "hello-ct", "img-hello-ct-1.0.0-1"]])
        self.assertLess(next(i for i, x in enumerate(lines) if "--export-journal local-zfs:subvol-9011-disk-0" in x),
                        next(i for i, x in enumerate(lines) if "pvesm free local-zfs:subvol-9011-disk-0" in x))

    UNIT = "etc/systemd/system/proxmox-regenerate-snakeoil.service"
    WANTS = "etc/systemd/system/first-boot-complete.target.wants/proxmox-regenerate-snakeoil.service"
    SNAKEOIL = {"etc/ssl/private/ssl-cert-snakeoil.key": "IMAGE KEY\n", "etc/ssl/certs/ssl-cert-snakeoil.pem": "CERT\n"}

    def refreshed(self, *rel):
        return os.path.join(self.d, "disk-subvol-9011-disk-2", *rel)

    def test_a_refresh_does_what_pct_create_does_with_the_images_snakeoil_key(self):
        """An image that keeps ssl-cert without an enabled ssl-cert.service holds its snakeoil pair: the refresh deletes
        the key and installs and enables the first-boot unit that makes the guest's own pair, as `pct create` does, and
        deletes the machine-id so the first start is a first boot (the unit's ConditionFirstBoot)."""
        self.node(image_files=self.SNAKEOIL)
        self.run_it()
        rc, out = self.run_it()   # build 2: the swap
        self.assertEqual(rc, 0, out)
        self.assert_swapped(2, 0, "img-hello-ct-1.0.0-2")
        self.assertFalse(os.path.lexists(self.refreshed("etc", "ssl", "private", "ssl-cert-snakeoil.key")),
                         "the image's key: gone before the first start")
        self.assertTrue(os.path.isfile(self.refreshed("etc", "ssl", "certs", "ssl-cert-snakeoil.pem")),
                        "the certificate stays: the unit runs only where it's there")
        self.assertFalse(os.path.lexists(self.refreshed("etc", "machine-id")), "the first start is a first boot")
        with open(self.refreshed(self.UNIT), encoding="utf-8") as f:
            unit = f.read()
        for line in ("ConditionFirstBoot=yes", "ConditionPathExists=/etc/ssl/certs/ssl-cert-snakeoil.pem",
                     "Before=first-boot-complete.target", "ExecStart=make-ssl-cert -f generate-default-snakeoil"):
            self.assertIn(line + "\n", unit)
        self.assertEqual(oct(os.stat(self.refreshed(self.UNIT)).st_mode & 0o777), "0o644")
        self.assertEqual(os.readlink(self.refreshed(self.WANTS)), "/" + self.UNIT, "enabled as Proxmox enables it")
        self.assertFalse(os.path.lexists(self.refreshed(self.WANTS + ".pvebakery-new")), "no temporary link left")
        self.assertIn("hello-ct-9011: the image's snakeoil key deleted; proxmox-regenerate-snakeoil.service makes its "
                      "own at its first boot", out)

    def test_an_images_own_regenerate_unit_is_kept_as_it_is(self):
        """The image already holds Proxmox's unit and its link (its build container's create made them): kept
        byte for byte, so the refreshed container's match a created one's and its baseline; only the key goes."""
        self.node(image_files=dict(self.SNAKEOIL, **{self.UNIT: "PROXMOX'S UNIT\n",
                                                     self.WANTS: ["link", "/" + self.UNIT]}))
        self.run_it()
        self.assertEqual(self.run_it()[0], 0)
        with open(self.refreshed(self.UNIT), encoding="utf-8") as f:
            self.assertEqual(f.read(), "PROXMOX'S UNIT\n")
        self.assertEqual(os.readlink(self.refreshed(self.WANTS)), "/" + self.UNIT)
        self.assertFalse(os.path.lexists(self.refreshed("etc", "ssl", "private", "ssl-cert-snakeoil.key")))

    def test_an_image_without_a_snakeoil_key_gets_no_unit(self):
        """ssl-cert purged (the default), or its pair already stripped: nothing of the unit's, nothing made under
        /etc/ssl or /etc/systemd; the machine-id still goes, as it does in `pct create`."""
        self.run_it()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.lexists(self.refreshed("etc", "ssl")))
        self.assertFalse(os.path.lexists(self.refreshed("etc", "systemd")))
        self.assertFalse(os.path.lexists(self.refreshed("etc", "machine-id")))
        self.assertNotIn("snakeoil", out)

    def test_a_symlinked_key_directory_is_refused_and_the_old_root_filesystem_runs_on(self):
        """A link on the way to the key (a tampered image): refused before anything is written through it, and the
        refresh fails while the old root filesystem still runs."""
        outside = os.path.join(self.d, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "ssl-cert-snakeoil.key"), "w", encoding="utf-8") as f:
            f.write("NOT THE GUEST'S\n")
        self.node(image_files={"etc/ssl/private": ["link", outside]})
        self.run_it()
        self.run_it()
        self.assertEqual(os.listdir(outside), ["ssl-cert-snakeoil.key"], "nothing deleted or written through the link")
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G", "not swapped")
        self.assertEqual(self.ct()["status"], "running")
        self.assertIn("/etc/ssl/private: a symlink in the container's tree", self.posts[-1][1])

    def test_a_failed_journal_export_is_posted_once_and_the_refresh_goes_on(self):
        self.run_it()
        self.run_it()
        self.node(journal_fail="pvebakery-vm-audit: export-journal: RuntimeError: no /var/log/journal in "
                               "local-zfs:subvol-9011-disk-0")
        self.assertEqual(self.run_it()[0], 0)
        self.assert_swapped(3, 2, "img-hello-ct-1.0.0-3")
        self.assertEqual(self.node()["freed"], [[OTHER, "local-zfs:subvol-9011-disk-0"]], "freed all the same")
        alerts = [t for a, t in self.posts if a]
        self.assertEqual(alerts, [":warning: hello-ct: the journal of CT 9011's local-zfs:subvol-9011-disk-0 "
                                  "(img-hello-ct-1.0.0-1) on node2 wasn't exported before its old root filesystem "
                                  "was freed: pvebakery-vm-audit: export-journal: RuntimeError: no /var/log/journal in "
                                  "local-zfs:subvol-9011-disk-0. The refresh went ahead without it."])
        self.assertIn("hello-ct refreshed: CT 9011 runs img-hello-ct-1.0.0-3.tar.zst", self.posts[-1][1])

    def test_a_refused_image_changes_nothing_and_leaves_no_swap_marker(self):
        """Checked where the container runs, before its swap marker and the new root filesystem, as a VM's swap is."""
        self.run_it()
        calls = []

        def check(node, image):   # a container's one check: where it runs, before its marker
            calls.append(node)
            raise pk.BuildFailed("refresh", "image check", f"{image} on {node}: planted. Nothing was changed.")
        self.patch("check_image", check)
        rootfs = self.ct()["cfg"]["rootfs"]
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        self.assertIn("guest hello-ct not refreshed (image check)", self.posts[-1][1])
        self.assertEqual(len(calls), 1, "no up-front check for a container: refresh_ct's comes first")
        self.assertEqual((self.ct()["status"], self.ct()["cfg"]["rootfs"]), ("running", rootfs))
        self.assertNotIn("swap", self.guests()["hello-ct"])

    def test_a_busy_container_is_asked_through_pct_exec_and_keeps_running(self):
        probe = "/usr/local/bin/idle-probe"
        self.tree["launch-templates"]["hello-ct"]["idleCheck"] = {"command": probe}
        self.run_it()
        self.node(fail=[probe])
        before = len(self.calls().splitlines())
        rc, out = self.run_it()   # build 2: its refresh finds the container busy
        self.assertEqual(rc, 0, out)
        self.assertIn("hello-ct: not refreshed now: CT 9011 isn't idle (exit 1: boom)", out)
        calls = "\n".join(self.calls().splitlines()[before:])
        self.assertIn("root@node2 pct exec 9011 --", calls)
        self.assertNotIn("/lxc/9011/status/shutdown", calls, "never stopped")
        probes = [sc for n, sc in self.node()["scripts"] if n == "hello-ct-9011" and probe in sc]
        self.assertEqual(len(probes), 1)
        self.assertIn(f"exec timeout -k 5 100 bash -c {probe}\n", probes[0], "under the guest's timeout there too")
        self.assertEqual((self.ct()["status"], self.ct()["cfg"]["rootfs"]),
                         ("running", "local-zfs:subvol-9011-disk-0,size=4G"))
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")
        self.assertEqual(pk.load_json(pk.idle_path())["hello-ct"]["skips"], 1)
        self.node(fail=[])
        fails, out = self.refresh(force=True)   # by name: asked again, idle now
        self.assertEqual(fails, 0, out)
        self.assertIn("hello-ct: idleCheck passed in CT 9011", out)
        self.assert_swapped(2, 0, "img-hello-ct-1.0.0-2")
        self.assertNotIn("hello-ct", pk.load_json(pk.idle_path()))

    def test_a_failed_health_check_puts_the_old_root_filesystem_back_by_itself(self):
        self.run_it()
        self.node(fail=["9011|ssh-keygen -yf"])   # planted: the new root filesystem's check fails
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest hello-ct not refreshed (health check)", text)
        self.assertIn("The guest that ran before still runs.", text)
        cfg = self.ct()["cfg"]
        self.assertEqual(self.ct()["status"], "running")
        self.assertEqual((cfg["rootfs"], cfg["unused0"]),
                         ("local-zfs:subvol-9011-disk-0,size=4G", "local-zfs:subvol-9011-disk-2"),
                         "the old one back, the failed one kept for a look")
        self.assertEqual(cfg["description"], "pvebakery-image: img-hello-ct-1.0.0-1\npvebakery-rollback: "
                                             "local-zfs:subvol-9011-disk-2 on node2", "recorded, so it's freed next")
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")
        self.assertEqual(self.node()["ha"], {"ct:9011": "started"})
        self.node(fail=[])
        fails, out = self.refresh(force=True)   # held since: asked for by name, it frees the failed one, swaps
        self.assertEqual(fails, 0, out)
        self.assert_swapped(3, 0, "img-hello-ct-1.0.0-2")
        self.assertEqual(self.node()["vols"][OTHER], ["subvol-9011-disk-0", "subvol-9011-disk-1", "subvol-9011-disk-3"])

    def test_a_refusal_beside_a_stopped_container_doesnt_say_it_runs(self):
        self.run_it()
        st = self.node()
        st["cts"]["9011"]["status"] = "stopped"
        self.node(st)
        self.tree["launch-templates"]["hello-ct"]["node"] = "node9"
        self.run_it()
        alert = [t for a, t in self.posts if a][-1]
        self.assertIn("guest hello-ct not refreshed (node)", alert)
        self.assertTrue(alert.endswith("The guest that ran before, CT 9011, is stopped."), alert)

    def hook_order(self):
        """The guest's pct exec scripts and the hook runs, in order: (kind, text)."""
        return [("hook", sc) if n.endswith(":hook") else ("exec", sc) for n, sc in self.node()["scripts"]
                if n in ("hello-ct-9011", "node2:hook")]

    def test_a_launch_hook_runs_on_the_containers_node_after_the_start_and_before_the_check(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(bakery.TREE, "launch-hooks", "hello-hook.sh")) as f:
            script = f.read()
        self.assertEqual(self.node()["hooks"], [[OTHER, "hello-hook.sh", "9011", script]],
                         "the file, on CT 9011's node")
        order = self.hook_order()
        kinds = [k for k, _ in order]
        self.assertEqual(kinds.count("hook"), 1)
        self.assertIn("systemctl is-system-running --wait", order[kinds.index("hook") - 2][1], "after the boot")
        self.assertIn("ssh-keygen -yf /etc/ssh/ssh_host_ed25519_key", order[kinds.index("hook") + 1][1],
                      "before the health check")
        self.assertIn("hello-ct-9011: launch hook ran for CT 9011", out)
        self.assertEqual(self.ct()["status"], "running")
        self.run_it()   # a refresh runs it again, for the new root filesystem
        self.assertEqual([h[:3] for h in self.node()["hooks"]], [[OTHER, "hello-hook.sh", "9011"]] * 2)

    def test_cron_files_that_cant_be_written_back_park_the_launch(self):
        self.node(cron_fail="subvol-9011-")   # the guest's, not the build's test container
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("hello-ct-9011: the image's cron and shadow files not written back: exit 2", text)
        self.assertIn("CT 9011 is left stopped, out of HA", text)
        self.assertEqual(self.ct()["status"], "stopped", "parked, as any failed launch")
        self.assertEqual(self.node().get("ha", {}), {})

    def test_a_symlinked_cron_directory_is_refused_and_nothing_is_written_through_it(self):
        outside = os.path.join(self.d, "outside")
        os.makedirs(outside)
        self.node(plant={"etc/cron.d": outside})   # in the guest's new tree only (the API create)
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("/etc/cron.d: a symlink or not a directory in the container's tree; nothing written", text)
        self.assertNotIn(self.rootfs(), [r for r, _ in self.node().get("cron_restored", [])], "no extract at all")
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(self.ct()["status"], "stopped", "parked")

    def test_a_failed_launch_hook_fails_the_launch(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        self.node(hook_fail="hello-hook launch hook: failed at line 9: pveum user token add")
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("launch hook", text)
        self.assertIn("hello-hook: exit 1: hello-hook launch hook: failed at line 9", text)
        self.assertEqual(self.ct()["status"], "stopped", "parked, as any failed launch")
        self.assertEqual(self.node()["ha"], {})

    def test_a_refresh_put_back_runs_the_hook_again_for_the_old_root_filesystem(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        self.run_it()
        self.node(fail=["9011|ssh-keygen -yf"])   # the new root filesystem's health check fails, after its hook ran
        self.run_it()
        self.assertIn("The guest that ran before still runs.", self.posts[-1][1])
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G")
        self.assertEqual(len(self.node()["hooks"]), 3, "the launch, the new root filesystem, the old one again")
        kinds = [k for k, _ in self.hook_order()]
        self.assertEqual(kinds[-1], "hook", "last: the old one's credentials made again once it runs")

    def test_a_put_back_whose_hook_fails_still_says_what_runs(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        self.run_it()
        self.node(fail=["9011|ssh-keygen -yf"], hook_fail="hello-hook launch hook: no quorum")
        rc, out = self.run_it()
        self.assertIn("The guest that ran before still runs.", self.posts[-1][1])
        self.assertIn("its launch hook failed (BuildFailed: hello-ct-9011: hello-hook: exit 1: "
                      "hello-hook launch hook: no quorum)"
                      "; the next refresh runs it again", out)
        self.assertEqual(self.ct()["status"], "running")

    def test_a_stop_after_the_swap_puts_the_old_one_back_and_ends_the_run(self):
        self.run_it()
        self.node(sigterm_on="\n} && { mountpoint -q /srv/data")   # the guest's check, not the test stage's
        self.run_it()
        self.assertIn("guest refresh stopped at hello-ct", self.posts[-1][1])
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G")
        self.assertEqual(self.ct()["status"], "running")

    def test_a_failure_before_the_stop_deletes_the_new_volume_and_changes_nothing(self):
        self.run_it()
        before = self.ct()
        self.node(extract_fail=True)
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest hello-ct not refreshed (extract)", text)
        self.assertIn("No space left on device", text)
        self.assertEqual(self.ct(), before)
        self.assertEqual(self.node()["vols"][OTHER], ["subvol-9011-disk-0", "subvol-9011-disk-1"],
                         "the new one deleted")
        self.assertEqual(self.node()["freed"], [[OTHER, "local-zfs:subvol-9011-disk-2"]])
        self.assertEqual(self.calls().count("/lxc/9011/status/shutdown"), 0, "never stopped")

    def test_an_unused_volume_no_refresh_recorded_ends_it_before_anything_changes(self):
        self.run_it()
        st = self.node()
        st["cts"]["9011"]["cfg"]["unused0"] = "local-zfs:subvol-9011-disk-7"   # hand work, say
        self.node(st)
        before = self.ct()
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("(unused): CT 9011 has unused0 local-zfs:subvol-9011-disk-7, which no refresh recorded", text)
        self.assertEqual(self.ct(), before)
        self.assertNotIn("allocs", self.node())

    def test_a_recorded_rollback_that_is_in_use_is_never_freed(self):
        self.run_it()
        self.run_it()
        st = self.node()   # note and unused0 edited by hand to name the data volume
        c = st["cts"]["9011"]["cfg"]
        c["unused0"] = "local-zfs:subvol-9011-disk-1"
        c["description"] = ("pvebakery-image: img-hello-ct-1.0.0-2\n"
                            "pvebakery-rollback: local-zfs:subvol-9011-disk-1 on node2")
        self.node(st)
        before = self.ct()
        self.run_it()
        self.assertIn("(unused): CT 9011's unused0 local-zfs:subvol-9011-disk-1 is also its mp1", self.posts[-1][1])
        self.assertEqual(self.ct(), before)
        self.assertIn("subvol-9011-disk-1", self.node()["vols"][OTHER], "the data volume kept")

    def ha_move(self, replicas):
        self.run_it()
        self.run_it()   # refreshed on node2: unused0 is disk-0
        st = self.node()
        st["cts"]["9011"]["node"] = "node3"   # HA moved it, onto the replicas
        st["vols"]["node3"] = replicas
        for j in st["repl"]:   # as Proxmox: the job to the node it moved to now points back at the one it left
            j["target"] = OTHER if j["target"] == "node3" else j["target"]
        self.node(st)
        self.assertEqual(self.run_it()[0], 0)
        self.assert_swapped(3, 2, "img-hello-ct-1.0.0-3", on="node3")
        self.assertEqual(self.node()["allocs"][-1], ["node3", "subvol-9011-disk-3", "4G"])
        self.assertIn("root@node3 pct exec 9011", self.calls())

    def test_after_an_ha_move_the_replicated_rollback_is_freed_on_the_new_node(self):
        # Replication copies unused volumes too: disk-0 came along
        self.ha_move(["subvol-9011-disk-0", "subvol-9011-disk-1", "subvol-9011-disk-2"])
        self.assertEqual(self.node()["freed"], [["node3", "local-zfs:subvol-9011-disk-0"]])
        self.assertEqual(self.node()["vols"]["node3"],
                         ["subvol-9011-disk-1", "subvol-9011-disk-2", "subvol-9011-disk-3"])
        self.assertNotIn("left on", self.posts[-1][1])

    def test_after_an_ha_move_before_replication_the_rollback_is_left_and_named(self):
        self.ha_move(["subvol-9011-disk-1", "subvol-9011-disk-2"])   # moved before disk-0 was replicated
        self.assertNotIn("freed", self.node(), "nothing freed: disk-0 isn't on node3")
        self.assertIn("; local-zfs:subvol-9011-disk-0 (the rollback before) wasn't on node3 and is left on node2, "
                      "where HA moved it from", self.posts[-1][1])

    def test_a_lost_state_entry_means_a_full_swap_never_a_skipped_check(self):
        self.run_it()
        self.run_it()   # on 1.0.0-2, its note naming it
        st = self.guests()
        st.pop("hello-ct")
        pk.write_json(pk.GUESTS, st)
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assert_swapped(3, 2, "img-hello-ct-1.0.0-2")   # swapped and checked again (the known limit)
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-2.tar.zst")

    def test_a_put_back_that_didnt_finish_is_never_recorded_as_up_to_date(self):
        self.run_it()
        self.node(fail=["9011|ssh-keygen -yf"])
        restore = pk.BuildFailed("refresh", "restore", "hello-ct-9011 may be down")
        with mock.patch.object(pk.CtGuest, "swap_back", side_effect=restore):
            self.run_it()   # the check failed and the put-back gave up: the new rootfs in, never passed
        cfg = self.ct()["cfg"]
        self.assertEqual(cfg["description"], "pvebakery-image: img-hello-ct-1.0.0-2", "no rollback line")
        self.assertEqual(cfg["rootfs"], "local-zfs:subvol-9011-disk-2,size=4G")
        self.assertIn("may be down. The refresh had failed first: hello-ct-9011: `{ systemctl is-active",
                      self.posts[-1][1])
        self.assertIn("swap", self.guests()["hello-ct"], "the marker stays")
        self.node(fail=[])
        fails, out = self.refresh()   # the marker: the old one put back, never taken as up to date
        self.assertEqual(fails, 1, out)
        self.assertNotIn("recorded, not swapped", out)
        self.assertIn("(resume): a refresh of CT 9011 onto img-hello-ct-1.0.0-2.tar.zst", self.posts[-1][1])
        self.assertEqual(self.ct()["cfg"]["rootfs"], "local-zfs:subvol-9011-disk-0,size=4G")
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")
        self.assertEqual(self.refresh()[0], 0, "then swapped again")
        self.assert_swapped(3, 0, "img-hello-ct-1.0.0-2")

    def test_a_parked_launch_started_by_hand_still_gets_a_full_swap_and_check(self):
        self.node(fail=["9011|ssh-keygen -yf"])
        self.run_it()   # the launch's check fails: parked, the note names the target, no guests.json entry
        self.assertEqual(self.ct()["status"], "stopped")
        st = self.node()
        st["cts"]["9011"]["status"] = "running"   # started by hand, still failing its check
        self.node(st)
        fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        self.assertNotIn("recorded, not swapped", out)
        self.assertIn("guest hello-ct not refreshed (health check)", self.posts[-1][1])
        self.assertNotIn("hello-ct", self.guests() if os.path.exists(pk.GUESTS) else {}, "never recorded as up to date")

    def test_the_swap_is_recorded_even_if_ha_and_replication_fail_after_it(self):
        self.run_it()
        real = pk.CtGuest.activate
        with mock.patch.object(pk.CtGuest, "activate", side_effect=RuntimeError("no such ha rule")):
            self.run_it()
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-2.tar.zst")
        self.assertIn("hello-ct refreshed", self.posts[-1][1])
        self.assertTrue(self.posts[-1][1].endswith("; HA/replication not done (RuntimeError): the next run tries "
                                                   "again"), self.posts[-1][1])
        n = len(self.node()["allocs"])
        with mock.patch.object(pk.CtGuest, "activate", real):
            self.assertEqual(self.refresh()[0], 0)
        self.assertEqual(len(self.node()["allocs"]), n, "no second swap onto the same image")

    # ---- a same-identity container swap cut off (as a same-identity VM's) ------------------------------------------
    OLD, NEW = "local-zfs:subvol-9011-disk-2", "local-zfs:subvol-9011-disk-3"

    def pinned_back(self):
        """CT 9011 on image 2 (disk-2, disk-0 its rollback), pinned back to 1: the next refresh_all swaps onto
        disk-3."""
        self.run_it()
        self.run_it()
        self.tree["launch-templates"]["hello-ct"]["pin"] = "img-hello-ct-1.0.0-1.tar.zst"

    def assert_resumed(self, fails, out, how):
        self.assertEqual(fails, 1, out)
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]), (self.OLD + ",size=4G", "running"),
                         "image 2's root filesystem back, running")
        self.assertNotIn("swap", self.guests()["hello-ct"], "the marker cleared")
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-2.tar.zst", "not up to date")
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest hello-ct not refreshed (resume): a refresh of CT 9011 onto "
                      "img-hello-ct-1.0.0-1.tar.zst", text)
        self.assertIn(how, text)
        self.assertIn("the next refresh tries the new image again", text)
        self.assertNotIn("The guest that ran before still runs", text)

    def assert_no_new_volume(self):
        self.assertNotIn("subvol-9011-disk-3", self.node()["vols"][OTHER], "the new volume freed")
        self.assertNotIn(self.NEW, json.dumps(self.ct()["cfg"]))

    def test_a_ct_killed_before_its_new_volume_is_made_is_left_running(self):
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "--filename subvol-9011-disk-3" in argv)
        sw = self.guests()["hello-ct"]["swap"]
        self.assertEqual((sw["rootfs"], sw["new"], sw["node"]), (self.OLD, self.NEW, OTHER), "written first")
        fails, out, c = self.resume()
        self.assertNotIn("/lxc/9011/status/shutdown", c, "running on its own root filesystem: not stopped")
        self.assertNotIn("--filename", c, "never swapped again in the same run")
        self.assert_resumed(fails, out, f"{self.OLD} was still in place")
        self.assert_no_new_volume()

    def test_a_ct_killed_while_ha_was_stopping_it_is_kept_running(self):
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "/lxc/9011/status/shutdown" in argv)
        self.node(ha={"ct:9011": "stopped"})   # HA has the request, and hasn't got to it yet
        self.failing("/cluster/ha/resources/ct:9011 --state started")
        fails, out, _ = self.resume()
        self.assertEqual(fails, 1, out)
        self.assertIn("whether HA is stopping it wasn't read or put right (CalledProcessError): it may go down",
                      self.posts[-1][1])
        self.assertIn("swap", self.guests()["hello-ct"], "the marker stays: the next run tries again")
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place; HA, still asked to stop it, was asked to keep "
                                        "it running")
        self.assertEqual(self.node()["ha"], {"ct:9011": "started"})
        self.assert_no_new_volume()

    def test_a_ct_killed_after_its_identity_is_written_frees_the_orphaned_volume(self):
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "pvesm free local-zfs:subvol-9011-disk-0" in argv)
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER], "made, referenced by nothing")
        fails, out, c = self.resume()
        self.assertNotIn("/lxc/9011/status/shutdown", c)
        self.assert_resumed(fails, out, f"{self.OLD} was still in place")
        self.assertIn([OTHER, self.NEW], self.node()["freed"])
        self.assert_no_new_volume()

    def orphaned(self):
        """Cut off with the new volume made and CT 9011 still running on its old root filesystem."""
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "pvesm free local-zfs:subvol-9011-disk-0" in argv)

    def test_a_ct_ha_moved_before_its_swap_says_where_the_new_volume_is(self):
        self.orphaned()
        st = self.node()
        st["cts"]["9011"]["node"] = "node3"
        st["vols"]["node3"] = ["subvol-9011-disk-3"]   # one of the same name there, which isn't this swap's
        self.node(st)
        fails, out, c = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place; {self.NEW} (never swapped in) may be left on "
                                        f"{OTHER}: free it by hand (root)")
        self.assertNotIn("pvesm free", c, "never freed by name on a node it wasn't made on")
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER])

    def test_a_new_volume_a_resume_cant_free_is_named_and_the_marker_cleared(self):
        self.orphaned()
        self.failing(f"pvesm free {self.NEW}")
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place; {self.NEW} (never swapped in) not deleted "
                                        "(BuildFailed): free it by hand (root)")
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER])

    def test_a_ct_on_a_root_filesystem_the_marker_doesnt_name_isnt_touched(self):
        self.orphaned()
        st = self.node()
        st["cts"]["9011"]["cfg"]["rootfs"] = "local-zfs:subvol-9011-disk-7,size=4G"   # put there by hand
        self.node(st)
        before = self.ct()
        for _ in range(2):   # and the marker stays, so every run says it
            posts = len(self.posts)
            fails, out, c = self.resume()
            self.assertEqual((fails, len(self.posts)), (1, posts + 1), out)
            self.assertIn(f"its rootfs is local-zfs:subvol-9011-disk-7, neither {self.OLD} nor {self.NEW}: not "
                          "touching it", self.posts[-1][1])
            self.assertEqual(self.ct(), before)
            self.assertNotIn("/lxc/9011/status/", c.replace("/lxc/9011/status/current", ""))
            self.assertNotIn("pvesm free", c)
            self.assertIn("swap", self.guests()["hello-ct"])

    def test_a_ct_killed_after_its_put_back_started_it_is_left_running(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        self.pinned_back()
        self.node(fail=["9011|ssh-keygen -yf"])   # the new one's health check: put back, then killed before the
        self.killed_at(on_write=lambda st: "swap" not in st.get("hello-ct", {"swap": 1}))   # marker was cleared
        self.node(fail=[])
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["rootfs"], cfg["unused0"], self.ct()["status"]),
                         (self.OLD + ",size=4G", self.NEW, "running"))
        hooks = len(self.node()["hooks"])
        fails, out, c = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place, {self.NEW} kept as unused0")
        self.assertNotIn("/lxc/9011/status/start", c)
        self.assertNotIn("/lxc/9011/status/shutdown", c)
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER], "recorded as the rollback, not freed")
        self.assertEqual(len(self.node()["hooks"]), hooks + 1, "the put-back's rerun wasn't recorded: once more")

    def test_a_good_ct_swap_that_cant_be_recorded_is_put_back_by_the_next_run(self):
        self.pinned_back()
        real = pk.write_json

        def write(path, state):
            if path == pk.guests_path() and "swap" not in state.get("hello-ct", {}):
                raise OSError(30, "Read-only file system")
            return real(path, state)
        with mock.patch.object(pk, "write_json", write):
            fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        self.assertIn("(state): CT 9011 runs img-hello-ct-1.0.0-1.tar.zst and passed its check, but guests.json "
                      "wasn't written (OSError)", self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]), (self.NEW + ",size=4G", "running"))
        self.assertIn("swap", self.guests()["hello-ct"], "the marker is still on disk")
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"the new root filesystem {self.NEW} was in, so {self.OLD} is back")
        self.assertEqual(self.ct()["cfg"]["unused0"], self.NEW, "the new volume kept for a look")
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER])

    def test_a_ct_killed_after_the_stop_is_started_again_with_an_alert(self):
        # never taken for "stopped by hand" and left down without an alert
        self.pinned_back()
        self.killed_at(at=lambda argv, data: f"--rootfs {self.NEW}" in argv)
        self.assertEqual(self.ct()["status"], "stopped")
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place (stopped): started again")
        self.assert_no_new_volume()

    def test_a_ct_killed_at_its_swap_gets_the_old_mount_path_back_even_if_only_that_line_went_in(self):
        # should Proxmox ever apply the mp1 line and not the root filesystem, the old
        # root filesystem must not start with the new mount path (no state, no live marker)
        self.pinned_back()
        self.tree["launch-templates"]["hello-ct"]["dataVolume"]["mountPoint"] = "/srv/state"
        self.killed_at(at=lambda argv, data: f"--rootfs {self.NEW}" in argv)
        self.assertEqual(self.guests()["hello-ct"]["swap"]["config"],
                         {"mp1": "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G"}, "the old line kept")
        st = self.node()
        st["cts"]["9011"]["cfg"]["mp1"] = "local-zfs:subvol-9011-disk-1,mp=/srv/state,backup=0,size=1G"   # half
        self.node(st)
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place (stopped): started again")
        self.assertEqual(self.ct()["cfg"]["mp1"], "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G")

    def test_a_put_back_that_never_swapped_sets_the_old_config_lines_again(self):
        """swap_back when the new root filesystem never went in: its config lines (the old values) set again before
        the start, in case a call applied some lines and not the root filesystem."""
        g = pk.CtGuest(self.tree["launch-templates"]["hello-ct"], 9011, None)
        g.node = OTHER
        order = mock.Mock()
        old_line = "local-zfs:subvol-9011-disk-1,mp=/srv/data,backup=0,size=1G"
        with contextlib.ExitStack() as patched:
            for owner, attr in ((pk, "api_task"), (pk.CtGuest, "stop"), (pk.CtGuest, "start"), (pk.CtGuest, "free")):
                patched.enter_context(mock.patch.object(owner, attr, getattr(order, attr)))
            patched.enter_context(mock.patch.object(pk.CtGuest, "disk", return_value="local-zfs:subvol-9011-disk-0"))
            g.swap_back("local-zfs:subvol-9011-disk-0", "local-zfs:subvol-9011-disk-2", "4G", "img", mock.Mock(),
                        {"mp1": old_line})
        names = [c[0] for c in order.mock_calls]
        self.assertEqual(names, ["stop", "free", "api_task", "start"])
        self.assertEqual(order.api_task.call_args[0][1:], ("set", g.api("/config"), "--mp1", old_line))
        order.reset_mock()
        with contextlib.ExitStack() as patched:
            for owner, attr in ((pk, "api_task"), (pk.CtGuest, "stop"), (pk.CtGuest, "start"), (pk.CtGuest, "free")):
                patched.enter_context(mock.patch.object(owner, attr, getattr(order, attr)))
            patched.enter_context(mock.patch.object(pk.CtGuest, "disk", return_value="local-zfs:subvol-9011-disk-0"))
            g.swap_back("local-zfs:subvol-9011-disk-0", "local-zfs:subvol-9011-disk-2", "4G", "img", mock.Mock(), {})
        self.assertEqual([c[0] for c in order.mock_calls], ["stop", "free", "start"], "no config: no set")
        order.reset_mock()
        order.api_task.side_effect = subprocess.CalledProcessError(255, "pvesh")
        log = mock.Mock()
        with contextlib.ExitStack() as patched:
            for owner, attr in ((pk, "api_task"), (pk.CtGuest, "stop"), (pk.CtGuest, "start"), (pk.CtGuest, "free")):
                patched.enter_context(mock.patch.object(owner, attr, getattr(order, attr)))
            patched.enter_context(mock.patch.object(pk.CtGuest, "disk", return_value="local-zfs:subvol-9011-disk-0"))
            g.swap_back("local-zfs:subvol-9011-disk-0", "local-zfs:subvol-9011-disk-2", "4G", "img", log,
                        {"mp1": old_line})
        self.assertEqual([c[0] for c in order.mock_calls], ["stop", "free", "api_task", "start"],
                         "a failed set is logged and it still starts")
        self.assertIn("its config lines not set again (CalledProcessError)", log.line.call_args[0][0])

    def test_a_ct_killed_after_the_swap_gets_its_old_root_filesystem_back(self):
        # never taken for hand work ("unused … which no refresh recorded") with the untested one left running
        self.pinned_back()
        was = str(self.ct()["cfg"]["memory"])
        self.tree["launch-templates"]["hello-ct"]["memoryMiB"] = 2048   # a field the swap sets
        self.killed_at(at=lambda argv, data: "/lxc/9011/status/start" in argv)
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["rootfs"], cfg["unused0"], cfg["memory"]),
                         (self.NEW + ",size=4G", self.OLD, "2048"), "swapped, its config with it")
        fails, out, c = self.resume()
        self.assert_resumed(fails, out, f"the new root filesystem {self.NEW} was in, so {self.OLD} is back")
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["unused0"], cfg["memory"]), (self.NEW, was), "kept for a look, its config back")
        self.assertEqual(cfg["description"], f"pvebakery-image: img-hello-ct-1.0.0-2\npvebakery-rollback: "
                                             f"{self.NEW} on node2", "recorded, so the next refresh frees it")
        self.assertNotIn("--filename", c)
        fails, out, _ = self.resume()   # the run after swaps once, freeing the cut-off one
        self.assertEqual(fails, 0, out)
        self.assertIn([OTHER, self.NEW], self.node()["freed"])
        self.assert_swapped(4, 2, "img-hello-ct-1.0.0-1")

    def killed_with_a_bigger_root(self):
        """Killed with image 1's new root filesystem of 8 GiB in, image 2's one of 4 GiB as unused0."""
        self.pinned_back()
        self.tree["launch-templates"]["hello-ct"]["rootDiskGiB"] = 8
        self.killed_at(at=lambda argv, data: "/lxc/9011/status/start" in argv)
        self.assertEqual(self.ct()["cfg"]["rootfs"], self.NEW + ",size=8G")

    def test_a_ct_killed_after_a_swap_to_a_bigger_root_gets_the_old_one_back_with_its_own_size(self):
        self.killed_with_a_bigger_root()
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} is back")   # with size=4G

    def test_a_marker_of_an_older_release_without_the_old_size_still_resumes(self):
        # v0.16.0's marker has only the new root filesystem's size: put back with that, as v0.16.0 does
        self.killed_with_a_bigger_root()
        st = self.guests()
        st["hello-ct"]["swap"].pop("size", None)
        pk.write_json(pk.GUESTS, st)
        fails, out, _ = self.resume()
        self.assertEqual(fails, 1, out)
        self.assertIn(f"{self.OLD} is back", self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]), (self.OLD + ",size=8G", "running"))
        self.assertNotIn("swap", self.guests()["hello-ct"], "the marker cleared")

    def test_a_ct_killed_during_the_health_check_gets_its_old_root_filesystem_back(self):
        self.tree["launch-templates"]["hello-ct"]["launchHook"] = "hello-hook"
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "ssh-keygen -yf" in argv + data and "9011" in argv)
        self.assertEqual(self.ct()["status"], "running", "up on the untested one")
        hooks = len(self.node()["hooks"])
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} is back")
        self.assertEqual(len(self.node()["hooks"]), hooks + 1, "the old one's credentials made again")

    def test_a_ct_killed_after_the_check_before_the_record_gets_its_old_root_filesystem_back(self):
        self.pinned_back()
        self.killed_at(on_write=lambda st: "swap" not in st.get("hello-ct", {"swap": 1}))
        self.assertIn("swap", self.guests()["hello-ct"], "nothing recorded the success")
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} is back")

    def test_a_ct_killed_mid_put_back_before_its_start_is_started_by_the_next_run(self):
        self.pinned_back()
        self.node(sigterm_on="ssh-keygen -yf")
        starts = []
        self.killed_at(at=lambda argv, data: "/lxc/9011/status/start" in argv
                       and (starts.append(1) or len(starts) == 2),
                       sigterm=True)   # the put-back's start: swapped back already, stopped
        self.node(sigterm_on="")
        cfg = self.ct()["cfg"]
        self.assertEqual((cfg["rootfs"], cfg["unused0"], self.ct()["status"]),
                         (self.OLD + ",size=4G", self.NEW, "stopped"))
        fails, out, _ = self.resume()
        self.assert_resumed(fails, out, f"{self.OLD} was still in place (stopped): started again, {self.NEW} kept "
                                        "as unused0")
        self.assertIn("subvol-9011-disk-3", self.node()["vols"][OTHER], "recorded as the rollback, not freed")

    def assert_stopped_on_old(self, *says):
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]), (self.OLD + ",size=4G", "running"),
                         "the put-back finished")
        self.assertNotIn("swap", self.guests()["hello-ct"], "the marker cleared")
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest refresh stopped at hello-ct: systemd stopped the run", text)
        for s in says:
            self.assertIn(s, text)

    def test_a_stop_during_the_put_back_after_a_failure_ends_the_run_once_its_done(self):
        self.pinned_back()
        self.node(fail=["9011|ssh-keygen -yf"])   # the new root filesystem's health check: an ordinary failure
        self.stopped_at(f"--rootfs {self.OLD}")   # the put-back's own swap
        self.assert_stopped_on_old("didn't pass in 2 tries")

    def test_a_stop_as_the_put_back_begins_doesnt_skip_it(self):
        self.pinned_back()
        self.node(fail=["9011|ssh-keygen -yf"])
        self.stopped_at(line="hello-ct: refresh failed (")
        self.assert_stopped_on_old("didn't pass in 2 tries")

    def test_a_stop_during_a_resume_ends_the_run_once_its_done(self):
        self.pinned_back()
        self.killed_at(at=lambda argv, data: "/lxc/9011/status/start" in argv)
        self.stopped_at(f"--rootfs {self.OLD}")
        self.assert_stopped_on_old("was cut off (killed, or its node went down)",
                                   f"the new root filesystem {self.NEW} was in, so {self.OLD} is back")

    def test_stop_deferred_keeps_a_stop_only_for_a_run_that_can_be_stopped(self):
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)   # as in a stop's own put-back
        try:
            with pk.stop_deferred():
                self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
                signal.raise_signal(signal.SIGTERM)
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
            signal.signal(signal.SIGTERM, pk.stopped)
            with pk.stop_deferred():
                pass
            self.assertIs(signal.getsignal(signal.SIGTERM), pk.stopped, "no stop: the handler back, nothing raised")
            done = []
            with self.assertRaises(pk.BuildFailed) as cm, pk.stop_deferred():
                signal.raise_signal(signal.SIGTERM)
                done.append(1)
            self.assertEqual((cm.exception.stage, done), ("stopped", [1]), "raised after the block")
            self.assertNotIn(". And ", cm.exception.detail)
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_a_ct_stop_whose_put_back_fails_says_both_and_ends_the_run(self):
        self.pinned_back()
        self.node(sigterm_on="ssh-keygen -yf")
        self.failing(f"--rootfs {self.OLD}", times=-1)
        previous = signal.signal(signal.SIGTERM, pk.stopped)
        try:
            with redirect_stdout(io.StringIO()), self.assertRaises(pk.BuildFailed) as cm:
                pk.refresh_all(self.tree, NOW)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(cm.exception.stage, "stopped")
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest refresh stopped at hello-ct: systemd stopped the run", text)
        self.assertIn(f"may be down: the new root filesystem failed and putting {self.OLD} back failed too", text)
        self.assertIn("swap", self.guests()["hello-ct"], "the marker stays: the next run puts it back")

    def test_a_ct_marker_that_cant_be_written_changes_nothing(self):
        self.pinned_back()
        real = pk.write_json

        def write(path, state):
            if path == pk.guests_path():
                raise OSError(30, "Read-only file system")
            return real(path, state)
        before, n = self.ct(), len(self.node()["allocs"])
        with mock.patch.object(pk, "write_json", write):
            fails, out = self.refresh()
        self.assertEqual(fails, 1, out)
        self.assertIn("(state): CT 9011 not refreshed: guests.json not writable (OSError)", self.posts[-1][1])
        self.assertEqual((self.ct(), len(self.node()["allocs"])), (before, n), "nothing made, never stopped")

    def test_a_ct_note_that_fails_after_a_good_swap_warns_and_is_written_next(self):
        self.pinned_back()
        self.failing("lxc/9011/config --description")
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        alert, text = self.posts[-1]
        self.assertFalse(alert, "a ✅, not a ❌ that put a healthy container back")
        self.assertIn("hello-ct refreshed: CT 9011 runs img-hello-ct-1.0.0-1.tar.zst", text)
        self.assertIn("its rollback note not done", text)
        self.assertEqual(self.ct()["cfg"]["description"], "pvebakery-image: img-hello-ct-1.0.0-1")
        n = len(self.node()["allocs"])
        self.assertEqual(self.refresh()[0], 0)   # up to date: the rollback line from guests.json, no second swap
        self.assertEqual(len(self.node()["allocs"]), n)
        self.assertEqual(self.ct()["cfg"]["description"], f"pvebakery-image: img-hello-ct-1.0.0-1\n"
                                                          f"pvebakery-rollback: {self.OLD} on node2")

    def test_a_ct_note_that_failed_doesnt_stop_the_next_images_swap(self):
        self.pinned_back()
        self.failing("lxc/9011/config --description")
        self.refresh()
        self.tree["launch-templates"]["hello-ct"].pop("pin")   # image 2 again: a swap, not the up-to-date pass
        fails, out = self.refresh()
        self.assertEqual(fails, 0, out)
        self.assertIn([OTHER, self.OLD], self.node()["freed"], "guests.json's record of unused0 taken")
        self.assert_swapped(4, 3, "img-hello-ct-1.0.0-2")

    def test_a_stopped_container_is_left_alone(self):
        self.run_it()
        st = self.node()
        st["cts"]["9011"]["status"] = "stopped"
        self.node(st)
        before = self.ct()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.ct(), before)
        self.assertFalse(self.posts[-1][0] and "hello-ct" in self.posts[-1][1], self.posts[-1])

    def test_a_pin_rolls_back_through_a_refresh(self):
        self.run_it()
        self.run_it()
        self.tree["launch-templates"]["hello-ct"]["pin"] = "img-hello-ct-1.0.0-1.tar.zst"
        self.assertEqual(self.refresh()[0], 0)
        self.assert_swapped(3, 2, "img-hello-ct-1.0.0-1")
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")

    def test_an_up_to_date_container_follows_its_templates_ha_and_replication(self):
        self.run_it()
        self.tree["launch-templates"]["hello-ct"].update(ha=False, replicate=False)
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual((self.node()["ha"], self.node()["repl"]), ({}, []))
        self.assertEqual(self.ct()["status"], "running")

    def test_a_symlink_in_the_tree_is_refused_and_nothing_is_written_outside(self):
        outside = os.path.join(self.d, "outside")
        for rel, msg in (("etc/pvebakery", "/etc/pvebakery/secrets: a symlink in the container's tree"),
                         ("etc/ssh/ssh_host_ed25519_key.pub", "ssh_host_ed25519_key.pub is a symlink")):
            self.setUp()
            outside = os.path.join(self.d, "outside")
            os.makedirs(outside)
            self.node(plant={rel: outside if rel == "etc/pvebakery" else os.path.join(outside, "k.pub")})
            rc, out = self.run_it()
            self.assertEqual(rc, 0, "the image is published either way")
            self.assertEqual(os.listdir(outside), [], f"{rel}: nothing written through the link")
            alert, text = self.posts[-1]
            self.assertTrue(alert)
            self.assertIn("guest hello-ct not refreshed (launch)", text)
            self.assertIn(msg, text)
            self.assertIn("CT 9011 is left stopped, out of HA and not started at boot", text)
            self.assertNotIn("still runs", text)
            c = self.ct()
            self.assertEqual((c["status"], c["cfg"]["onboot"]), ("stopped", "0"))
            self.assertEqual((self.node().get("ha", {}), self.node().get("repl", [])), ({}, []))
            self.assertNotIn("/lxc/9011/status/start", self.calls(), "never started")
            self.assertNotIn("hello-ct", self.guests() if os.path.exists(pk.GUESTS) else {})

    def test_a_failed_health_check_leaves_it_stopped_out_of_ha_and_alone_after(self):
        self.node(fail=["9011|ssh-keygen -yf /etc/ssh"])
        self.run_it()
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("(launch): hello-ct-9011: `{ systemctl is-active -q hello.service", text)
        self.assertIn("didn't pass in 2 tries. CT 9011 is left stopped, out of HA", text)
        c = self.ct()
        self.assertEqual((c["status"], c["cfg"]["onboot"]), ("stopped", "0"))
        self.assertEqual((self.node().get("ha", {}), self.node().get("repl", [])), ({}, []))
        self.assertIn("cfg", c, "kept for a look, with its data volume")
        self.assertIn("mp1", c["cfg"])
        n = len(self.posts)
        self.node(fail=[])
        fails, out = self.refresh()   # the next run: left alone, not recreated, no second alert
        self.assertEqual((fails, len(self.posts)), (0, n))
        self.assertIn("CT 9011 is stopped (a launch that failed parks it; or stopped by hand): not refreshed", out)
        self.assertEqual(self.ct()["status"], "stopped")
        self.assertEqual(self.calls().count("\npvesh create /nodes/node2/lxc --vmid"), 1)

    def test_a_stop_during_the_launch_parks_it_and_ends_the_run(self):
        self.node(sigterm_on="\n} && { mountpoint -q /srv/data")   # the guest's check, not the test stage's
        self.run_it()
        self.assertEqual(self.ct()["status"], "stopped")
        self.assertEqual(self.node().get("ha", {}), {})
        self.assertIn("guest refresh stopped at hello-ct", self.posts[-1][1])

    def test_a_stop_while_a_failed_launch_is_parked_ends_the_run_once_its_parked(self):
        self.tree["launch-templates"]["hello-ct"]["enabled"] = False
        self.run_it()   # the image only
        self.enable("hello-ct")
        self.node(fail=["9011|ssh-keygen -yf /etc/ssh"])
        self.stopped_at("/lxc/9011/status/shutdown")
        self.assertEqual(self.ct()["status"], "stopped")
        self.assertEqual(self.node().get("ha", {}), {})
        self.assertIn("guest refresh stopped at hello-ct: systemd stopped the run", self.posts[-1][1])
        self.assertIn("CT 9011 is left stopped", self.posts[-1][1])

    def test_a_pin_launches_the_pinned_image(self):
        self.tree["launch-templates"]["hello-ct"]["enabled"] = False
        self.run_it()
        self.run_it()
        self.enable("hello-ct")
        self.tree["launch-templates"]["hello-ct"]["pin"] = "img-hello-ct-1.0.0-1.tar.zst"
        self.assertEqual(self.refresh()[0], 0)
        self.assertEqual(self.ct()["image"], "pvebakery:vztmpl/img-hello-ct-1.0.0-1.tar.zst")
        self.assertEqual(self.guests()["hello-ct"]["image"], "img-hello-ct-1.0.0-1.tar.zst")

    def test_a_vmid_that_isnt_ours_is_never_touched(self):
        self.node(others=[{"type": "lxc", "vmid": 9011, "node": OTHER, "tags": "something-else", "name": "x",
                           "status": "running"}])
        self.run_it()
        self.assertIn("CT 9011 isn't tagged pvebakery-guest;lt-hello-ct; not touching it", self.posts[-1][1])
        self.assertNotIn("/nodes/node2/lxc --vmid", self.calls())

    def test_an_image_not_on_its_node_yet_waits(self):
        self.node(unreachable=[OTHER])   # distribution can't reach node2
        self.run_it()
        self.assertTrue(any("img-hello-ct-1.0.0-1.tar.zst isn't in pvebakery:vztmpl on node2 yet" in t
                            for _, t in self.posts), self.posts)
        self.assertIsNone(self.ct())

    def host_files(self, disk):
        """(the host keys in root filesystem <disk> by file, its sshd drop-in)."""
        ssh = os.path.join(self.d, f"disk-subvol-9011-disk-{disk}", "etc", "ssh")
        out = {}
        for n in sorted(os.listdir(ssh)):
            if n != "sshd_config.d":
                with open(os.path.join(ssh, n)) as f:
                    out[n] = f.read()
        with open(os.path.join(ssh, "sshd_config.d", "pvebakery-host-key.conf")) as f:
            return out, f.read()

    def secret_file(self, name):
        with open(os.path.join(self.secrets, name)) as f:
            return f.read()

    OLD_KEY = {"name": "hello-ct-ssh-host-ed25519", "type": "ed25519"}
    NEW_KEY = {"name": "hello-ct-p384", "type": "ecdsa-p384"}

    def test_a_rotation_offers_both_host_keys_and_then_the_new_one(self):
        self.assertEqual(self.run_it()[0], 0)
        old = self.secret_file("hello-ct-ssh-host-ed25519")
        lt = self.tree["launch-templates"]["hello-ct"]
        lt["hostKey"] = [self.OLD_KEY, self.NEW_KEY]
        rc, out = self.run_it()   # build 2 swaps the container onto it
        self.assertEqual(rc, 0, out)
        files, conf = self.host_files(2)
        self.assertEqual(files["ssh_host_ed25519_key"], old, "the key clients know, not made again")
        self.assertEqual(files["ssh_host_ecdsa_key"], self.secret_file("hello-ct-p384"))
        self.assertTrue(files["ssh_host_ecdsa_key.pub"].startswith("ecdsa-sha2-nistp384 "))
        self.assertEqual(sorted(files), ["ssh_host_ecdsa_key", "ssh_host_ecdsa_key.pub", "ssh_host_ed25519_key",
                                         "ssh_host_ed25519_key.pub"])
        self.assertEqual(conf, "HostKey /etc/ssh/ssh_host_ed25519_key\nHostKey /etc/ssh/ssh_host_ecdsa_key\n")
        self.assertTrue(any(n == "hello-ct-9011" and "sshd -T" in sc for n, sc in self.node()["scripts"]))
        self.assertIn("sshd offers ed25519 and ecdsa-p384", out)
        for part in (old.splitlines()[1], files["ssh_host_ecdsa_key"].splitlines()[1]):
            self.assertNotIn(part, self.calls() + out)
        new = self.secret_file("hello-ct-p384")
        lt["hostKey"] = [self.NEW_KEY]
        lt["healthCheck"]["baked"] = "true"
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        disk = self.ct()["cfg"]["rootfs"].split(",")[0].rsplit("-", 1)[1]
        files, conf = self.host_files(disk)
        self.assertEqual((sorted(files), files["ssh_host_ecdsa_key"], conf),
                         (["ssh_host_ecdsa_key", "ssh_host_ecdsa_key.pub"], new,
                          "HostKey /etc/ssh/ssh_host_ecdsa_key\n"))
        self.assertEqual(self.secret_file("hello-ct-ssh-host-ed25519"), old, "the old key's file is left alone")

    def test_a_guest_whose_sshd_wont_offer_the_keys_gets_its_old_root_filesystem_back(self):
        self.assertEqual(self.run_it()[0], 0)
        self.tree["launch-templates"]["hello-ct"]["hostKey"] = [self.OLD_KEY, self.NEW_KEY]
        self.node(fail=["9011|sshd -T"])
        self.assertEqual(self.run_it()[0], 0, "the image is published either way")
        self.assertIn("guest hello-ct not refreshed (host keys)", self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"].split(",")[0], self.ct()["status"]),
                         ("local-zfs:subvol-9011-disk-0", "running"))
        self.assertEqual(self.holds()["hello-ct"]["step"], "host keys")
        before = len(self.calls())
        self.refresh()
        self.assertNotIn("/lxc/9011/status/shutdown", self.calls()[before:], "held: not stopped again every run")

    def test_a_key_of_another_type_than_the_templates_is_refused(self):
        key = os.path.join(self.secrets, "hello-ct-p384")
        pk.run([pk.SSH_KEYGEN, "-q", "-t", "ecdsa", "-b", "256", "-N", "", "-f", key])
        before = self.secret_file("hello-ct-p384")
        self.tree["launch-templates"]["hello-ct"]["hostKey"] = [self.NEW_KEY]
        self.run_it()
        self.assertIn("hello-ct-p384.pub isn't one ecdsa-p384 public key, and a key that's there is never made again: "
                      "a key of another type needs a name of its own", self.posts[-1][1])
        self.assertEqual(self.secret_file("hello-ct-p384"), before, "never replaced")
        self.assertIsNone(self.ct(), "nothing made")

    def test_a_type_the_nodes_ssh_keygen_lacks_says_which_openssh_has_it(self):
        fake = os.path.join(self.d, "old-ssh-keygen")   # as Debian 13's 10.0 answers
        with open(fake, "w") as f:
            f.write("#!/bin/sh\necho 'unknown key type mldsa44-ed25519' >&2\nexit 1\n")
        os.chmod(fake, 0o755)
        real, lt = pk.SSH_KEYGEN, self.tree["launch-templates"]["hello-ct"]
        plain, typed = lt["hostKey"], [{"name": "hello-ct-pq", "type": "mldsa44-ed25519"}]
        says = ("hello-ct-pq: this node's ssh-keygen can't make a mldsa44-ed25519 key (it needs OpenSSH 10.6 or "
                "later): unknown key type mldsa44-ed25519")
        self.patch("SSH_KEYGEN", fake)
        lt["hostKey"] = typed
        self.run_it()
        self.assertIn(says, self.posts[-1][1])
        self.assertFalse(os.path.exists(os.path.join(self.secrets, "hello-ct-pq")))
        self.assertIsNone(self.ct(), "no container made, so none to clean up: a later run launches it")
        self.patch("SSH_KEYGEN", real)
        lt["hostKey"] = plain
        self.assertEqual(self.refresh()[0], 0)
        was = self.ct()
        self.patch("SSH_KEYGEN", fake)
        lt["hostKey"] = typed
        self.run_it()   # a new image: a running container
        self.assertIn(says, self.posts[-1][1])
        self.assertEqual((self.ct()["cfg"]["rootfs"], self.ct()["status"]), (was["cfg"]["rootfs"], "running"))
        self.assertNotIn("swap", self.guests()["hello-ct"], "before the marker and the new volume")
        self.assertNotIn("hello-ct", self.holds() or {}, "nothing was stopped, so it's tried at every run")

    def test_a_host_key_file_that_cant_be_read_says_so(self):
        key = os.path.join(self.secrets, "hello-ct-ssh-host-ed25519")
        pk.run([pk.SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", key])
        with open(key, "w") as f:
            f.write("damaged\n")
        self.run_it()
        self.assertIn("hello-ct-ssh-host-ed25519: this node's ssh-keygen can't read it (damaged, or it has a "
                      "passphrase): ", self.posts[-1][1])
        self.assertIsNone(self.ct())

    def test_a_host_key_that_doesnt_match_its_pub_is_refused(self):
        key = os.path.join(self.secrets, "hello-ct-ssh-host-ed25519")
        for k in (key, os.path.join(self.secrets, "other")):
            pk.run([pk.SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", k])
        shutil.copy(os.path.join(self.secrets, "other.pub"), key + ".pub")
        self.run_it()
        self.assertIn("hello-ct-ssh-host-ed25519.pub isn't hello-ct-ssh-host-ed25519's public key", self.posts[-1][1])
        self.assertIsNone(self.ct(), "nothing made")

