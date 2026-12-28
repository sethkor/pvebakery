"""Building a container image (recipe kind lxc): a container from Proxmox's Debian template, driven by pct exec,
exported as a root-filesystem tarball read as its mapped root, tested in a second container made from that tarball;
then distributed to every node's vztmpl and pruned by its lifecycle. hello-ct's pipeline on the stub node."""
import gzip
import hashlib
import json
import os
import re
import shlex
import subprocess
from unittest import mock

import bakery
from _lxc import Lxc
from bakery import LOCAL, LXC_PARENT, OTHER, pk


class BuildLxc(Lxc, bakery.BuildBase):
    shared_lib = True   # the cluster's copy in this node's lib

    def setUp(self):
        super().setUp()
        self.lxc_setUp()

    def test_a_container_build_on_the_preferred_node(self):
        # created, driven by pct exec and exported on the preferred node; published here
        self.tree["infrastructure"]["default"] = {**self.tree["infrastructure"]["default"], "preferredNode": OTHER}
        self.node(nodes={LOCAL: "online", OTHER: "online"})
        cache = os.path.join(self.d, "nodes", OTHER, "vztmpl")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, LXC_PARENT["file"]), "wb") as f:   # as pveam cached it there
            f.write(b"TEMPLATE")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertEqual(len(re.findall(rf"root@{OTHER} timeout --foreground -k 60 900 pct create 99\d\d ", c)), 2,
                         "the build and the test container")
        self.assertIn(f"root@{OTHER} pct exec 99", c)
        self.assertIn(f"root@{OTHER} bash -c 'set -o pipefail; lxc-usernsexec -m u:0:100000:65536", c, "exported there")
        self.assertIn(f"root@{OTHER} sha512sum " + os.path.join(pk.VZTMPL_DIR, LXC_PARENT["file"]), c, "its parent")
        self.assertTrue(os.path.exists(self.image()), "published here")
        self.assertEqual(self.node()["cts"], {}, "both destroyed")

    def test_an_ubuntu_container_from_proxmoxs_ubuntu_template(self):
        """hello-ct-ubuntu: Proxmox's Ubuntu 24.04 template as the parent, Ubuntu's no-updates step (no snapd to
        purge), the OVAL scan in the test container, and the baseline skipping systemd-networkd's eth0.network, where
        Proxmox writes an Ubuntu container's network, instead of Debian's /etc/network/interfaces."""
        f = "ubuntu-24.04-standard_24.04-2_amd64.tar.zst"
        with open(os.path.join(pk.VZTMPL_DIR, f), "wb") as fh:
            fh.write(b"UBUNTU-TEMPLATE")
        self.parent = {"version": "24.04-2", "file": f, "sha512": hashlib.sha512(b"UBUNTU-TEMPLATE").hexdigest()}
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct-ubuntu": dict(t["pipelines"]["hello-ct-ubuntu"], enabled=True)}
        rc, out = self.run_it("hello-ct-ubuntu")
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertRegex(c, rf"pct create \d+ pvebakery:vztmpl/{re.escape(f)} --hostname bake-hello-ct-ubuntu-1-build")
        build, tst = self.scripts("build"), self.scripts("test")
        nu = next(sc for sc in build if "apt-daily.timer" in sc)
        self.assertIn(pk.no_updates("ubuntu-24.04-standard", {}), nu)
        self.assertIn("ua-timer.service", nu)
        self.assertNotIn("snapd", nu, "the template has none")
        self.assertEqual(sum("oscap oval eval" in sc for sc in tst), 1, "scanned in the test container")
        self.assertFalse(any("debsecan" in sc for sc in tst + build))
        with open(os.path.join(self.d, "lib", "images", "hello-ct-ubuntu", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["kind"], m["parent"]["source"], m["parent"]["version"]),
                         ("lxc", "ubuntu-24.04-standard", "24.04-2"))
        self.assertEqual(m["cves"]["scanner"], "oscap oval eval, Canonical USN OVAL")
        self.assertIn("/etc/systemd/network/eth0.network", m["baseline"]["skip"])
        self.assertNotIn("/etc/network/interfaces", m["baseline"]["skip"])
        self.assertEqual(self.state()["hello-ct-ubuntu"]["sources"]["ubuntu-24.04-standard"], "24.04-2")
        self.assertEqual(self.node()["cts"], {}, "both destroyed")

    def test_an_ubuntu_26_04_container_from_proxmoxs_template(self):
        """hello-ct-ubuntu26: Proxmox's Ubuntu 26.04 template, the same Ubuntu steps as 24.04's (no snapd to purge),
        the OVAL scan, the baseline skipping eth0.network."""
        f = "ubuntu-26.04-standard_26.04-1_amd64.tar.zst"
        with open(os.path.join(pk.VZTMPL_DIR, f), "wb") as fh:
            fh.write(b"RESOLUTE-TEMPLATE")
        self.parent = {"version": "26.04-1", "file": f, "sha512": hashlib.sha512(b"RESOLUTE-TEMPLATE").hexdigest()}
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct-ubuntu26": dict(t["pipelines"]["hello-ct-ubuntu26"], enabled=True)}
        rc, out = self.run_it("hello-ct-ubuntu26")
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), rf"pct create \d+ pvebakery:vztmpl/{re.escape(f)} "
                                       r"--hostname bake-hello-ct-ubuntu26-1-build")
        build, tst = self.scripts("build"), self.scripts("test")
        nu = next(sc for sc in build if "apt-daily.timer" in sc)
        self.assertIn(pk.no_updates("ubuntu-26.04-standard", {}), nu)
        self.assertNotIn("snapd", nu, "the template has none")
        self.assertEqual(sum("oscap oval eval" in sc for sc in tst), 1, "scanned in the test container")
        with open(os.path.join(self.d, "lib", "images", "hello-ct-ubuntu26", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["kind"], m["parent"]["source"], m["parent"]["version"]),
                         ("lxc", "ubuntu-26.04-standard", "26.04-1"))
        self.assertIn("/etc/systemd/network/eth0.network", m["baseline"]["skip"])
        self.assertEqual(self.state()["hello-ct-ubuntu26"]["sources"]["ubuntu-26.04-standard"], "26.04-1")

    def test_an_almalinux_container_from_proxmoxs_almalinux_template(self):
        """hello-ct-almalinux: Proxmox's AlmaLinux 10 template (an xz tarball) as the parent, the rpm family's steps
        (dnf upgrade, component 1.1.0's dnf branch, dnf's no-updates step and container seal, rpm's package list), the
        ALSA OVAL scan in the test container, and the baseline skipping NetworkManager's eth0 keyfile and
        /etc/sysconfig/network instead of Debian's /etc/network/interfaces
        (https://github.com/sethkor/pvebakery/issues/115)."""
        f = "almalinux-10-default_20250930_amd64.tar.xz"
        with open(os.path.join(pk.VZTMPL_DIR, f), "wb") as fh:
            fh.write(b"ALMA-TEMPLATE")
        self.parent = {"version": "20250930", "file": f, "sha512": hashlib.sha512(b"ALMA-TEMPLATE").hexdigest()}
        self.node(oval_out="oval 2026-12-09T23:11:00 10 1200 2\n"
                           "alsa ALSA-2026:1234 free CVE-2026-1111:high:N\n"
                           "alsa ALSA-2026:1240 free CVE-2026-2222:medium:L\nend 2\n")
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct-almalinux": dict(t["pipelines"]["hello-ct-almalinux"], enabled=True)}
        rc, out = self.run_it("hello-ct-almalinux")
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertRegex(c, rf"pct create \d+ pvebakery:vztmpl/{re.escape(f)} "
                            r"--hostname bake-hello-ct-almalinux-1-build")
        build, tst = self.scripts("build"), self.scripts("test")
        rpm = pk.FAMILIES["rpm"]
        self.assertTrue(any(rpm.upgrade in sc for sc in build), "dnf upgrade, not apt's")
        self.assertFalse(any(pk.FAMILIES["deb"].upgrade in sc for sc in build))
        self.assertTrue(any("dnf install -y -q python3" in sc for sc in build), "component 1.1.0's dnf branch")
        nu = next(sc for sc in build if "dnf-makecache.timer" in sc)
        self.assertIn(pk.no_updates("almalinux-10-standard", {}), nu)
        self.assertNotIn("apt-daily.timer", nu)
        self.assertTrue(any("dnf clean all" in sc for sc in build), "dnf's container seal")
        self.assertTrue(any(rpm.package_list in sc for sc in build), "rpm's package list")
        self.assertTrue(any(rpm.owned_check.split("@DIR@")[0] in sc for sc in build), "rpm's config dir owner check")
        self.assertEqual(sum("oscap oval eval" in sc for sc in tst), 1, "scanned in the test container")
        self.assertTrue(any("org.almalinux.alsa" in sc for sc in tst), "with AlmaLinux's ALSA OVAL")
        self.assertFalse(any("debsecan" in sc for sc in tst + build))
        with open(os.path.join(self.d, "lib", "images", "hello-ct-almalinux", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["kind"], m["parent"]["source"], m["parent"]["version"]),
                         ("lxc", "almalinux-10-standard", "20250930"))
        for x in ("bash 5.2.26-6.el10", "python3 3.12.11-2.el10"):
            self.assertIn(x, m["packages"], "rpm's package list, in the manifest")
        self.assertEqual(m["cves"]["scanner"], "oscap oval eval, AlmaLinux ALSA OVAL")
        self.assertEqual((m["cves"]["fixable"], m["cves"]["high"], m["cves"]["remote"]), (2, 1, 1))
        self.assertIn("/etc/NetworkManager/system-connections/eth0.nmconnection", m["baseline"]["skip"])
        self.assertIn("/etc/sysconfig/network", m["baseline"]["skip"])
        self.assertNotIn("/etc/network/interfaces", m["baseline"]["skip"])
        self.assertEqual(self.state()["hello-ct-almalinux"]["sources"]["almalinux-10-standard"], "20250930")
        self.assertEqual(self.node()["cts"], {}, "both destroyed")

    def test_a_rocky_container_from_proxmoxs_rocky_template(self):
        """hello-ct-rocky: Proxmox's Rocky Linux 10 template (an xz tarball) as the parent, the rpm family's steps as
        AlmaLinux's, its CVEs from the test container's own dnf updateinfo (no OVAL: remote recorded as unknown), and
        the same EL10 network files skipped as AlmaLinux's."""
        f = "rockylinux-10-default_20251001_amd64.tar.xz"
        with open(os.path.join(pk.VZTMPL_DIR, f), "wb") as fh:
            fh.write(b"ROCKY-TEMPLATE")
        self.parent = {"version": "20251001", "file": f, "sha512": hashlib.sha512(b"ROCKY-TEMPLATE").hexdigest()}
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct-rocky": dict(t["pipelines"]["hello-ct-rocky"], enabled=True)}
        rc, out = self.run_it("hello-ct-rocky")
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), rf"pct create \d+ pvebakery:vztmpl/{re.escape(f)} "
                                       r"--hostname bake-hello-ct-rocky-1-build")
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertTrue(any(pk.FAMILIES["rpm"].upgrade in sc for sc in build), "dnf upgrade, not apt's")
        self.assertTrue(any("dnf install -y -q python3" in sc for sc in build), "component 1.1.0's dnf branch")
        self.assertTrue(any(pk.no_updates("rocky-10-standard", {}) in sc for sc in build))
        # The units the build enabled are pinned in a preset of ours, or the created container's first boot (a full
        # preset-all: pct create deletes the machine-id) disables them under EL's `disable *`
        seal = [sc for sc in build if "/etc/machine-id" in sc]
        self.assertEqual(len(seal), 1, "one container seal")
        self.assertEqual(pk.seal_preset(), f"50-{pk.UNIT_PREFIX}-enabled.preset")
        self.assertIn(f"p=/etc/systemd/system-preset/{pk.seal_preset()}\n", seal[0])
        self.assertNotIn("@PRESET@", seal[0])
        self.assertLess(seal[0].index("system-preset"), seal[0].index(": > /etc/machine-id"))
        self.assertFalse(any("system-preset" in sc for sc in tst))
        self.assertEqual(sum(pk.UPDATEINFO_SCAN in sc for sc in tst), 1, "scanned in the test container")
        self.assertFalse(any("oscap" in sc or "debsecan" in sc for sc in tst + build))
        with open(os.path.join(self.d, "lib", "images", "hello-ct-rocky", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["kind"], m["parent"]["source"], m["parent"]["version"]),
                         ("lxc", "rocky-10-standard", "20251001"))
        self.assertEqual(m["cves"], {"fixable": 2, "high": 1, "remote": None,
                                     "scanner": "dnf updateinfo, Rocky Linux advisories"})
        self.assertIn("/etc/NetworkManager/system-connections/eth0.nmconnection", m["baseline"]["skip"])
        self.assertIn("/etc/sysconfig/network", m["baseline"]["skip"])
        self.assertEqual(self.state()["hello-ct-rocky"]["sources"]["rocky-10-standard"], "20251001")
        self.assertEqual(self.node()["cts"], {}, "both destroyed")

    def test_an_alpine_container_from_proxmoxs_alpine_template(self):
        """hello-ct-alpine (https://github.com/sethkor/pvebakery/issues/151): Proxmox's Alpine 3.24 template (an xz
        tarball) as the parent, the apk family's steps (bash put in through sh first, apk upgrade, component 1.2.0's
        apk and OpenRC branches, apk's no-updates step and container seal), its CVEs from the test container's
        installed packages against 3.24's secdb (the fixtures': 16, severity unknown), and ifupdown's network file
        skipped as Debian's."""
        f = "alpine-3.24-default_20261105_amd64.tar.xz"
        with open(os.path.join(pk.VZTMPL_DIR, f), "wb") as fh:
            fh.write(b"ALPINE-TEMPLATE")
        self.parent = {"version": "20261105", "file": f, "sha512": hashlib.sha512(b"ALPINE-TEMPLATE").hexdigest()}
        secdb = os.path.join(bakery.REPO, "tests", "fixtures", "secdb")

        def fetch(url):
            with open(os.path.join(secdb, url.rsplit("/", 2)[1] + "-" + url.rsplit("/", 1)[1]), "rb") as fh:
                return fh.read()
        bakery.patch(self, "secdb_fetch", fetch)
        with open(os.path.join(secdb, "apk-scan-alpine-3.24-default.txt"), encoding="utf-8") as fh:
            self.node(apk_scan_out=fh.read())   # what the scan prints in the template's container
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct-alpine": dict(t["pipelines"]["hello-ct-alpine"], enabled=True)}
        rc, out = self.run_it("hello-ct-alpine")
        self.assertEqual(rc, 0, out)
        self.assertRegex(self.calls(), rf"pct create \d+ pvebakery:vztmpl/{re.escape(f)} "
                                       r"--hostname bake-hello-ct-alpine-1-build")
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertEqual(build[0], pk.APK_BOOTSTRAP, "bash first, through sh")
        self.assertTrue(any(pk.UPGRADE_APK in sc for sc in build), "apk upgrade, not apt's or dnf's")
        self.assertTrue(any("apk add -q python3" in sc for sc in build), "component 1.2.0's apk branch")
        self.assertTrue(any("rc-update add hello default" in sc for sc in build), "and its OpenRC service")
        self.assertTrue(any(pk.no_updates("alpine-3.24-standard", {}) in sc for sc in build))
        self.assertIn(pk.SEAL_LXC_APK, build)
        self.assertEqual(sum(pk.APK_SCAN in sc for sc in tst), 1, "scanned in the test container")
        self.assertFalse(any("oscap" in sc or "debsecan" in sc or "updateinfo" in sc for sc in tst + build))
        with open(os.path.join(self.d, "lib", "images", "hello-ct-alpine", "1.0.0-1.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual((m["kind"], m["parent"]["source"], m["parent"]["version"]),
                         ("lxc", "alpine-3.24-standard", "20261105"))
        self.assertEqual(m["cves"], {"fixable": 16, "high": None, "remote": None,
                                     "scanner": "apk installed database, Alpine secdb"})
        self.assertIn("/etc/network/interfaces", m["baseline"]["skip"])
        self.assertEqual(self.state()["hello-ct-alpine"]["sources"]["alpine-3.24-standard"], "20261105")
        self.assertEqual(self.node()["cts"], {}, "both destroyed")

    def test_the_rpm_container_seal_pins_enabled_units_and_instances_in_a_preset(self):
        """PRESET_ENABLED under bash, its /etc/systemd a temporary directory and systemctl a fake: a template's
        enabled instances (wants and requires links) one line per template, first, in first-seen order; then each
        unit list-unit-files calls enabled. A failing systemctl fails the step, leaving no preset written."""
        etc = os.path.join(self.d, "etc-systemd")
        wants = os.path.join(etc, "system", "multi-user.target.wants")
        reqs = os.path.join(etc, "system", "network.target.requires")
        os.makedirs(wants)
        os.makedirs(reqs)
        for d, n in ((wants, "wg-quick@wg0.service"), (wants, "openvpn-server@a.b.service"),
                     (reqs, "wg-quick@wg1.service"), (wants, "hello.service"), (wants, "getty@.service")):
            os.symlink("/usr/lib/systemd/system/x", os.path.join(d, n))
        bindir = os.path.join(self.d, "fakebin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "systemctl")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
        script = pk.PRESET_ENABLED.replace("/etc/systemd", etc).replace("@PRESET@", "50-x-enabled.preset")
        preset = os.path.join(etc, "system-preset", "50-x-enabled.preset")

        def run(systemctl):
            with open(fake, "w", encoding="utf-8") as f:
                f.write(systemctl)
            os.chmod(fake, 0o755)
            return subprocess.run(["bash", "-c", "set -eu\n" + script], capture_output=True, text=True,
                                  timeout=30, env=env).returncode
        listed = "printf 'hello.service enabled enabled\\ncrond.service enabled enabled\\n'"
        self.assertEqual(run(f"#!/bin/sh\n{listed}\n"), 0)
        with open(preset, encoding="utf-8") as f:
            self.assertEqual(f.read(), "enable openvpn-server@.service a.b\n"
                                       "enable wg-quick@.service wg0 wg1\n"
                                       "enable hello.service\nenable crond.service\n")
        os.remove(preset)
        self.assertNotEqual(run("#!/bin/sh\nexit 1\n"), 0)
        self.assertFalse(os.path.exists(preset))

    def test_keep_auto_updates_holds_apts_timers_in_the_test_container(self):
        """keepAutoUpdates: true: the test container boots with apt's timers live, so they're held once it's up and
        before its first test phase; the build container never runs the hold."""
        self.tree["recipes"]["hello-ct"]["1.0.0"]["keepAutoUpdates"] = True
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertIn("systemctl is-system-running --wait", tst[0])
        self.assertEqual(tst[1], pk.TEST_HOLD_APT, "held once the container is up")
        self.assertIn("http://127.0.0.1:8080/", tst[2], "then the test phase")
        self.assertEqual(sum(sc == pk.TEST_HOLD_APT for sc in tst), 1)
        self.assertFalse(any(pk.TEST_HOLD_APT in sc for sc in build))

    def test_an_apk_family_container_puts_bash_in_through_sh_first(self):
        """The apk family's container build (Debian's template given apk's profile: the stub runs it otherwise
        unchanged, https://github.com/sethkor/pvebakery/issues/151): its bootstrap through /bin/sh first, before the
        readiness check (bash's), then apk's upgrade, and apk's container seal; the test container, made from the
        image, which has bash, runs none; with keepAutoUpdates its hold is apk's."""
        bakery.patch(self, "family_of", lambda parent: pk.FAMILIES["apk"], module="integrity")
        self.tree["recipes"]["hello-ct"]["1.0.0"]["keepAutoUpdates"] = True
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertEqual(build[:3], [pk.APK_BOOTSTRAP, pk.CT_READY, pk.UPGRADE_APK])
        self.assertIn(pk.SEAL_LXC_APK, build)
        self.assertIn(pk.APK_PACKAGE_LIST, build)
        self.assertFalse(any(pk.SEAL_LXC in sc for sc in build), "not apt's seal")
        self.assertNotIn(pk.APK_BOOTSTRAP, tst)
        self.assertEqual(tst[:2], [pk.CT_READY, pk.TEST_HOLD_APK])
        self.assertEqual(self.calls().count('/bin/sh -c f=$(mktemp) && cat > "$f" && sh "$f"'), 1,
                         "one script through sh: the bootstrap")

    def test_builds_tests_and_publishes_a_container_image(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual(st["cts"], {}, "build and test containers destroyed")
        self.assertEqual(st["vms"], {})
        c = self.calls()
        create = re.search(r"pct create (\d+) (\S+) --hostname bake-hello-ct-1-build (.*)", c)
        self.assertEqual(create.group(2), f"pvebakery:vztmpl/{LXC_PARENT['file']}")
        for opt in ("--tags pvebakery-build", "--unprivileged 1", "--features nesting=1", "--rootfs local-zfs:4",
                    "--onboot 0", "name=eth0,bridge=vmbr0,ip=dhcp"):
            self.assertIn(opt, create.group(3))
        test = re.search(r"pct create (\d+) (\S+) --hostname bake-hello-ct-1-test", c)
        self.assertRegex(test.group(2), "^" + re.escape(os.path.join(self.d, "staging", "run_")) + "[^/]+"
                         "/img-hello-ct-1.0.0-1.tar.zst$",
                         "the test container is made from the exported file, before it's published")
        self.assertNotIn("qm ", c, "no VM anywhere")
        build, tst = self.scripts("build"), self.scripts("test")
        self.assertIn("systemctl is-system-running --wait", build[0], "waits for boot and its lease")
        self.assertIn("full-upgrade", build[1])
        self.assertIn("systemctl is-system-running --wait", build[2], "restarted after the upgrade, up again")
        self.assertEqual(st["reboots"], 1, "the build container, once")
        self.assertRegex(c, r"pct reboot \d+ ")
        self.assertEqual(build[3], pk.purge_ssl_cert(), "ssl-cert's purge, before the components")
        self.assertIn("python3-minimal", build[4], "hello-ct's first step, on the restarted system")
        self.assertIn("> '/var/www/hello/index.html'", build[6])
        self.assertIn("systemd-analyze verify", build[9], "validate, in the build container")
        self.assertIn("purge -y -q unattended-upgrades", build[10], "rebuild, not patch")
        self.assertIn("dpkg-query", build[11])
        self.assertIn("dpkg -S", build[12], "no package owns guest.config_dir, checked before the seal and baseline")
        self.assertEqual(pk.strip_snakeoil(), build[13], "the snakeoil pair, right before the seal")
        self.assertIn(": > /etc/machine-id", build[14], "the container's seal")
        seal = build[14]
        self.assertLess(seal.index("Storage=volatile"), seal.index("find /var/log -type f -delete"),
                        "the journal goes to /run before the logs go")
        self.assertIn("/run/systemd/journald.conf.d/", seal, "a runtime drop-in: nothing in the image to undo")
        self.assertLess(seal.index("systemctl stop systemd-update-utmp"), seal.index("find /var/log"))
        self.assertNotIn("cloud-init", seal)
        self.assertIn("sha256sum | gzip -9 | base64", build[15], "the baseline, after the seal")
        reads = self.node()["reads_large"]
        self.assertEqual(len(reads), 1, "pct exec's pipe carries a container's baseline in one read")
        self.assertIn(f"tail -c +1 '{reads[0][0]}' | head -c", build[16])
        self.assertIn(f"rm -f '{reads[0][0]}'", build[17], "then the file goes")
        self.assertIn("systemctl is-system-running --wait", tst[0])
        self.assertIn("http://127.0.0.1:8080/", tst[1])
        self.assertIn("test -s '/run/pvebakery/secrets/hello-ct-test-secret'", tst[2], "where testSecrets go")
        # hello-ct's launch writes its host key's sshd drop-in and drops Proxmox's other keys; then its baked check,
        # exactly as the launch template has it
        d, f, conf = pk.HOST_KEY_CONF
        self.assertIn(f"printf %s 'HostKey /etc/ssh/ssh_host_ed25519_key\n' > {d}/{f}", tst[3])
        self.assertIn("rm -f ssh_host_rsa_key ssh_host_rsa_key.pub", tst[3])
        self.assertTrue(tst[3].startswith("set -eu\ncd /etc/ssh\n"), "never an rm outside /etc/ssh")
        self.assertEqual(tst[4], self.tree["launch-templates"]["hello-ct"]["healthCheck"]["baked"])
        self.assertIn("debsecan", tst[5])
        mapped = [m for m in st["mapped"] if " -cpf " in m]
        self.assertEqual(len(mapped), 1, "only the export's tar: nothing deleted from the node")
        self.assertEqual(len(st["mapped"]), 4, "and the test container's cron and shadow files: a listing, a look at "
                         "the shadow file and an extract")
        self.assertIn("tar -C", mapped[0])
        # the test container gets the image's /etc/crontab, /etc/cron.d and /etc/shadow back, over pct create's, before
        # its start; nothing below /etc/cron.d and no other directory; the build container, from the parent, doesn't
        (root, names), = st["cron_restored"]
        self.assertEqual(names, ["./etc/crontab", "./etc/cron.d/e2scrub_all", "./etc/shadow"])
        self.assertTrue(re.fullmatch(r".*/disk-subvol-99\d\d-disk-0", root), root)
        self.assertIn("tar -xpf - -C " + root + " --numeric-owner", " ".join(st["mapped"]))
        lines = c.splitlines()
        tv = re.search(r"pct create (\d+) \S+ --hostname bake-hello-ct-1-test", c).group(1)
        self.assertLess(next(i for i, x in enumerate(lines) if "--no-recursion" in x),
                        max(i for i, x in enumerate(lines) if f"pct start {tv}" in x),
                        "before its start (the build container may have had the same VMID)")
        self.assertIn("--one-file-system --numeric-owner --xattrs --acls -cpf - .", mapped[0])
        self.assertIn("lxc-usernsexec -m u:0:100000:65536 -m g:0:100000:65536 -- tar", c, "as the mapped root")
        with open(self.image(), encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("ZSTD(TAR of "), "tar piped through zstd")
        self.assertEqual([f for f in os.listdir(pk.IMPORT_DIR) if f != bakery.VM_PARENT["file"]], [],
                         "nothing in :import but the VM parent")
        with open(os.path.join(self.d, "lib", "images", "hello-ct", "1.0.0-1.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual((m["kind"], m["file"], m["parent"]["file"]),
                         ("lxc", "img-hello-ct-1.0.0-1.tar.zst", LXC_PARENT["file"]))
        self.assertNotIn("reset", m, "the warm pool's reset is a VM measurement")
        self.assertIn("/etc/network/interfaces", m["baseline"]["skip"])
        with open(self.image(), "rb") as f:
            self.assertEqual(m["sha512"], hashlib.sha512(f.read()).hexdigest())
        self.assertTrue(os.path.isfile(os.path.join(self.d, "lib", "baselines", "img-hello-ct-1.0.0-1.files.gz")),
                        "the baseline stays on the runner after the build's distribute")
        s = self.state()["hello-ct"]
        self.assertEqual((s["build"], s["sources"]), (1, {"debian-13-standard": "13.6-1"}))
        self.assertEqual(len(self.posts), 1, self.posts)
        alert, text = self.posts[0]
        self.assertFalse(alert)
        self.assertIn("image img-hello-ct-1.0.0-1 built and tested", text)
        self.assertNotIn("reset", text)
        self.assertIn(f"; on {LOCAL}", text, "one node online: the runner")
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "staging emptied")

    def test_keep_zero_publishes_no_container_image(self):
        self.tree["pipelines"]["hello-ct"]["lifecycle"] = {"keep": 0}
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(self.image()))
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "staging emptied")
        self.assertIn("; not published (lifecycle.keep 0)", self.posts[-1][1])

    # ---- distribution and the lifecycle

    def remote(self, node, store="vztmpl"):
        return os.path.join(self.d, "nodes", node, store)

    def test_image_goes_to_every_online_nodes_vztmpl_with_its_hash_checked(self):
        self.node(nodes={LOCAL: "online", "node3": "online", OTHER: "offline"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        img = "img-hello-ct-1.0.0-1.tar.zst"
        with open(self.image(), "rb") as a, open(os.path.join(self.remote("node3"), img), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertFalse(os.listdir(self.remote("node3", "import")), "a container image isn't a VM import")
        self.assertFalse(os.path.exists(os.path.join(self.d, "nodes", OTHER)), "offline node skipped")
        ssh = "\n".join(self.node()["ssh"])
        part = shlex.quote(f"{self.remote('node3')}/{img}.part")   # quoted as the shell needs (the test dir: as is)
        self.assertIn(f"cat > {part}", ssh, "written as a .part")
        self.assertIn(f"sha512sum {part}", ssh, "checked on the node")
        self.assertIn(f"mv -f {part} {shlex.quote(self.remote('node3') + '/' + img)}", ssh)
        self.assertTrue(os.path.isfile(os.path.join(self.d, "nodes", "node3", "lib", "baselines",
                                                    "img-hello-ct-1.0.0-1.files.gz")), "its baseline too")
        alert, text = self.posts[-1]
        self.assertFalse(alert)
        self.assertIn(f"; on {', '.join(sorted([LOCAL, 'node3']))}", text)
        self.assertNotIn("aren't copied", out)

    def test_a_copy_with_the_wrong_hash_is_removed_and_alerts(self):
        self.node(nodes={LOCAL: "online", "node3": "online", "bad": "online"}, corrupt=["bad"])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, "built and published; distribution failing is its own alert")
        self.assertEqual(os.listdir(self.remote("bad")), [], "no .part and no bad copy left")
        self.assertTrue(os.listdir(self.remote("node3")))
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("not copied to every node", text)
        self.assertIn("sha512", text)

    def test_a_node_failing_doesnt_stop_the_others(self):
        self.node(nodes={LOCAL: "online", "gone": "online", "node3": "online"}, unreachable=["gone"])
        self.run_it()
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 1)
        self.assertTrue(any("gone: FAILED" in x for x in out), out)
        self.assertEqual(os.listdir(self.remote("node3")), ["img-hello-ct-1.0.0-1.tar.zst"])

    def test_lifecycle_keeps_a_container_image_a_guest_runs(self):
        keep = pk.lifecycle_keep(self.tree)
        old = [f"img-hello-ct-0.9.0-{b}.tar.zst" for b in range(1, keep + 2)]
        # A recipe's build number only ever grows, so the build below is numbered after the old ones: the lifecycle
        # places an image with no manifest here (node3's) by that number. The runner had the newest of them once.
        was_here = os.path.join(pk.VZTMPL_DIR, old[-1])
        with open(was_here, "w", encoding="utf-8") as fh:
            fh.write("x")
        rc, out = self.run_it()   # published; node3 joins after it, so it's copied below
        self.assertEqual(rc, 0, out)
        os.remove(was_here)
        new = f"img-hello-ct-1.0.0-{keep + 2}.tar.zst"
        r = self.remote("node3")
        os.makedirs(r)
        for f in old:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        # the guest's note names the image without .tar.zst
        with mock.patch.object(pk, "running_images", lambda: {"img-hello-ct-0.9.0-1"}):
            self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        left = os.listdir(r)
        self.assertIn(new, left, "copied: so prune ran again after the copy")
        self.assertIn(old[0], left, "a guest runs it")
        self.assertNotIn(old[1], left)
        self.assertEqual(out.count(f"lifecycle: {old[0]} kept on node3: a guest still runs it"), 1,
                         "logged once, not again by the prune after the copy")

    def test_lifecycle_keeps_the_newest_three_builds_by_build_time(self):
        for _ in range(4):
            rc, out = self.run_it()
            self.assertEqual(rc, 0, out)
        self.node(nodes={LOCAL: "online", "node3": "online"})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        want = [f"img-hello-ct-1.0.0-{n}.tar.zst" for n in (3, 4, 5)]
        self.assertEqual(sorted(f for f in os.listdir(pk.VZTMPL_DIR) if f.startswith("img-")), want)
        self.assertEqual(sorted(os.listdir(self.remote("node3"))), want, "only the newest 3 copied")
        self.assertIn(LXC_PARENT["file"], os.listdir(pk.VZTMPL_DIR), "the parent in use stays")
        self.assertIn(f"lifecycle: img-hello-ct-1.0.0-2.tar.zst moved to the recycle bin on {LOCAL}", out)
        self.assertIn("img-hello-ct-1.0.0-2.tar.zst", os.listdir(pk.BIN), "the runner's copy waits in the bin")

    def test_lifecycle_goes_by_build_time_not_version(self):
        # A reverted bump: 1.1.0 built first, then 1.0.0 again; the oldest built goes, not the lowest version
        mdir = os.path.join(self.d, "lib", "images", "hello-ct")
        os.makedirs(mdir)
        for v, n, at in (("1.1.0", 1, "2026-10-10T03:00"), ("1.1.0", 2, "2026-10-11T03:00"),
                         ("1.0.0", 3, "2026-10-12T03:00"), ("1.0.0", 4, "2026-10-13T03:00")):
            f = f"img-hello-ct-{v}-{n}.tar.zst"
            with open(self.image(f), "w", encoding="utf-8") as fh:
                fh.write(f)
            with open(os.path.join(mdir, f"{v}-{n}.json"), "w", encoding="utf-8") as fh:
                json.dump({"image": f[:-8], "file": f, "created": at, "sha512": "x", "size": 5}, fh)
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(f for f in os.listdir(pk.VZTMPL_DIR) if f.startswith("img-")),
                         ["img-hello-ct-1.0.0-3.tar.zst", "img-hello-ct-1.0.0-4.tar.zst",
                          "img-hello-ct-1.1.0-2.tar.zst"])

    def test_parents_keep_the_newest_three_in_debian_order_and_nothing_else_is_touched(self):
        r = self.remote("node3")
        os.makedirs(r)
        files = ["debian-13-standard_13.6-1_amd64.tar.zst", "debian-13-standard_13.7-1_amd64.tar.zst",
                 "debian-13-standard_13.9-1_amd64.tar.zst", "debian-13-standard_13.10-1_amd64.tar.zst",
                 "debian-12-standard_12.12-1_amd64.tar.zst", "ubuntu-24.04-standard_24.04-2_amd64.tar.zst",
                 "someone-elses.tar.zst", "img-other-1.0.0-1.tar.zst.part"]
        for f in files:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        for f in files[:4]:   # and the runner's own
            with open(self.image(f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(os.listdir(r)), sorted(files[1:]), "13.6-1 goes, not 13.10-1")
        self.assertNotIn("debian-13-standard_13.6-1_amd64.tar.zst", os.listdir(pk.VZTMPL_DIR))
        self.assertIn("debian-13-standard_13.10-1_amd64.tar.zst", os.listdir(pk.VZTMPL_DIR))
        self.assertNotIn("/var/lib/vz", "\n".join(self.node().get("ssh", [])), "never local:vztmpl")

    def test_an_xz_container_parent_is_pruned_beyond_keep_on_every_node(self):
        """Proxmox's AlmaLinux template is a .tar.xz: its builds beyond the newest `keep` go from vztmpl on the runner
        and on another node, as a .tar.zst parent's do (https://github.com/sethkor/pvebakery/issues/115)."""
        r = self.remote("node3")
        os.makedirs(r)
        files = [f"almalinux-10-default_{d}_amd64.tar.xz" for d in ("20250101", "20250601", "20250930", "20251201")]
        for f in files + ["almalinux-9-default_20240911_amd64.tar.xz"]:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        for f in files:   # and the runner's own
            with open(self.image(f), "w", encoding="utf-8") as fh:
                fh.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertNotIn(files[0], os.listdir(r), "the oldest goes from node3")
        self.assertNotIn(files[0], os.listdir(pk.VZTMPL_DIR), "and from the runner")
        for f in files[1:]:
            self.assertIn(f, os.listdir(r))
            self.assertIn(f, os.listdir(pk.VZTMPL_DIR))
        self.assertIn("almalinux-9-default_20240911_amd64.tar.xz", os.listdir(r), "not a built-in parent's: untouched")
        self.assertIn(f"lifecycle: {files[0]} deleted on node3", out)
        self.assertIn(f"lifecycle: {files[0]} deleted on {LOCAL}", out)

    def test_remove_refuses_files_that_arent_ours(self):
        for f in ("debian-12-standard_12.12-1_amd64.tar.zst", "debian-13-standard_13.6-1_amd64.tar.gz",
                  "subvol-101-disk-0.tar.zst", "../debian-13-standard_13.6-1_amd64.tar.zst"):
            with self.assertRaises(RuntimeError, msg=f):
                pk.remove_file("node3", LOCAL, f, print)

    def test_a_container_parent_no_recipe_names_keeps_no_build_cache_recorded(self):
        """As test_build_vm's for a VM parent: debian-13-standard, named by no recipe, loses every build cache()
        recorded from :vztmpl, on the runner and the other nodes, the newest too, with one line naming it; a build it
        never recorded is only trimmed to `keep`; ubuntu-24.04-standard, still named, keeps its newest `keep`."""
        for vs in self.tree["recipes"].values():
            for rv in vs.values():
                if rv["parent"] == "debian-13-standard":
                    rv["parent"] = "ubuntu-24.04-standard"
        self.assertNotIn("debian-13-standard", pk.named_parents(self.tree))
        r = self.remote("node3")
        os.makedirs(r)
        debian = [f"debian-13-standard_13.{v}-1_amd64.tar.zst" for v in (6, 7, 9)]
        by_hand = "debian-13-standard_13.10-1_amd64.tar.zst"   # the newest, not in the record
        ubuntu = [f"ubuntu-24.04-standard_24.04-{v}_amd64.tar.zst" for v in (1, 2, 3, 4)]
        for f in [*debian, by_hand, *ubuntu]:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("x")
        for f in debian:   # and the runner's own (LXC_PARENT's 13.6-1 is there already)
            with open(self.image(f), "w", encoding="utf-8") as fh:
                fh.write("x")
        record = os.path.join(self.d, "parents.json")
        self.patch("PARENTS_RECORD", record)
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"debian-13-standard": {"newest": "13.9-1", "builds": {
                d.split("_")[1]: {"file": d, "nodes": {}} for d in debian}}}, f)
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertEqual(sorted(os.listdir(r)), sorted([by_hand, *ubuntu[1:]]),
                         "every recorded Debian build goes; the one it never recorded stays")
        self.assertFalse([f for f in os.listdir(pk.VZTMPL_DIR) if f in debian], "the runner's too")
        self.assertIn(f"lifecycle: {debian[2]} deleted on node3", out)
        cleared = [x for x in out if "no recipe names it" in x]
        self.assertEqual(cleared, ["lifecycle: debian-13-standard: no recipe names it, so every build cache() "
                                   "recorded is cleared"], "one line, once for every node, naming only that parent")
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 0, out)
        self.assertFalse([x for x in out if "no recipe names it" in x], "nothing left to clear: no line")

    def test_a_malformed_parents_record_entry_is_skipped_not_the_whole_record(self):
        """cached_parent_files skips only a malformed entry (a parent or build that isn't a mapping, a file that
        isn't a string), so the rest is still cleared; a record that isn't JSON, or isn't a mapping, lists nothing."""
        record = os.path.join(self.d, "parents.json")
        self.patch("PARENTS_RECORD", record)
        good = "debian-13-standard_13.6-1_amd64.tar.zst"
        for body, want in [
                ({"debian-13-standard": {"builds": {"13.6-1": {"file": good}, "13.7-1": "junk", "13.9-1": {"file": 9},
                                                    "13.10-1": {}}},
                  "ubuntu-24.04-standard": {"builds": ["not", "a", "mapping"]}, "x": "junk", "y": {}}, {good}),
                ([good], set()), ("not json", set())]:
            with open(record, "w", encoding="utf-8") as f:
                f.write(body if isinstance(body, str) else json.dumps(body))
            self.assertEqual(pk.cached_parent_files(), want, body)
        os.remove(record)
        self.assertEqual(pk.cached_parent_files(), set(), "missing")

    def test_a_node_short_of_space_is_still_pruned(self):
        self.run_it()
        r = self.remote("node3")
        os.makedirs(r)
        for n in (1, 2, 3, 4):   # another recipe's old builds, filling node3
            with open(os.path.join(r, f"img-other-1.0.0-{n}.tar.zst"), "w", encoding="utf-8") as f:
                f.write("x")
        self.node(nodes={LOCAL: "online", "node3": "online"}, avail={"node3": 2**30})
        out = []
        self.assertEqual(pk.distribute(self.tree, log=out.append), 1, out)
        self.assertEqual(sorted(os.listdir(r)), [f"img-other-1.0.0-{n}.tar.zst" for n in (2, 3, 4)])
        self.assertTrue(any("GiB free" in x for x in out), out)

    def test_distribution_has_a_time_budget(self):
        self.run_it()
        self.node(nodes={LOCAL: "online", "node3": "online"})
        out = []
        self.patch("DISTRIBUTE_BUDGET", -1)
        self.assertEqual(pk.distribute(self.tree, log=out.append), 1)
        self.assertTrue(any("are used up" in x for x in out), out)
        self.assertFalse(os.path.isdir(self.remote("node3")) and os.listdir(self.remote("node3")), "nothing copied")

    def test_stopped_while_copying_still_reports(self):
        self.node(nodes={LOCAL: "online", "node3": "online"}, sigterm_copy=True)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, "built and published")
        self.assertFalse(self.posts[-2][0], "the success post")
        self.assertTrue(self.posts[-1][0])
        self.assertIn("not copied to every node", self.posts[-1][1])

    def test_a_var_log_symlink_out_of_the_tree_fails_the_export(self):
        # a compromised build points /var at the node's tree; nothing there is touched
        outside = os.path.join(self.d, "outside")
        os.makedirs(os.path.join(outside, "log"))
        with open(os.path.join(outside, "log", "keep"), "w", encoding="utf-8") as f:
            f.write("the node's")
        rootfs = os.path.join(self.d, "disk-subvol-9900-disk-0")
        os.makedirs(rootfs)
        os.symlink(outside, os.path.join(rootfs, "var"))
        self.assert_failed_cleanly(self.run_it()[0], "build (export)")
        self.assertIn("/var/log in the container isn't a directory of its own", self.posts[-1][1])
        self.assertEqual(self.node().get("mapped", []), [], "no tar, no find: nothing run as its mapped root")
        self.assertEqual(os.listdir(os.path.join(outside, "log")), ["keep"])

    def test_next_build_counts_container_images(self):
        for _ in range(2):
            rc, out = self.run_it()
            self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(self.image("img-hello-ct-1.0.0-2.tar.zst")))

    def assert_failed_cleanly(self, rc, stage, name="hello-ct"):
        self.assertEqual(rc, 1)
        self.assertFalse([f for f in os.listdir(pk.VZTMPL_DIR) if f.startswith("img-")], "nothing published")
        self.assertEqual(self.node()["cts"], {}, "containers destroyed on failure")
        self.assertFalse(os.listdir(os.path.join(self.d, "staging")), "no exported file left")
        self.assertFalse(os.path.exists(os.path.join(self.d, "lib", "images", name)), "no manifest")
        alert, text = self.posts[-1]
        self.assertTrue(alert, "an alert")
        self.assertIn(f"image pipeline {name} failed at {stage}", text)
        return self.state()[name]["failed"]

    def test_a_failing_baked_health_check_publishes_nothing(self):
        """The launch template's baked check fails in the test container, with the launch's drop-in written, so the
        build fails."""
        self.node(fail=["test|ssh-keygen -yf /etc/ssh/ssh_host_ed25519_key"])
        self.assert_failed_cleanly(self.run_it()[0], "test (hello-ct baked health check)")
        self.assertIn(pk.HOST_KEY_CONF[1], self.scripts("test")[3], "the drop-in went in first")

    def test_a_host_key_layout_that_cant_be_written_publishes_nothing(self):
        self.node(fail=["test|" + pk.HOST_KEY_CONF[1]])
        self.assert_failed_cleanly(self.run_it()[0], "test (hello-ct host key layout)")
        self.assertNotIn("ssh-keygen -yf", "".join(self.scripts("test")), "the baked check never ran without it")

    def test_the_planted_failing_test_publishes_nothing(self):
        # hello-ct plus a component whose test always fails
        self.tree["components"]["planted-failure"] = {"1.0.0": {
            "name": "planted-failure", "description": "A test that always fails", "schemaVersion": 1.0,
            "phases": [{"name": "test", "steps": [{"name": "PlantedFailure", "action": "ExecuteBash", "inputs": {
                "commands": ["echo 'planted failure (pvebakery proof)' >&2", "exit 1"]}}]}]}}
        recipe = dict(self.tree["recipes"]["hello-ct"]["1.0.0"], name="hello-ct-planted")
        recipe["components"] = recipe["components"] + [{"name": "planted-failure", "version": "1.0.0"}]
        self.tree["recipes"]["hello-ct-planted"] = {"1.0.0": recipe}
        self.tree["pipelines"]["hello-ct-planted"] = dict(self.tree["pipelines"]["hello-ct"], name="hello-ct-planted",
                                                          recipe="hello-ct-planted/1.0.0")
        self.node(fail=["test|planted failure (pvebakery proof)"])   # the stub runs nothing: as if it exited 1
        f = self.assert_failed_cleanly(self.run_it("hello-ct-planted")[0], "test (planted-failure PlantedFailure)",
                                       "hello-ct-planted")
        self.assertEqual(f["recipe"], "hello-ct-planted/1.0.0")
        self.assertIn("planted failure", self.scripts("test")[3], "it ran in the test container")
        self.assertNotIn("hello-ct", self.state(), "hello-ct's own builds aren't held by it")

    def test_a_failing_snakeoil_step_fails_the_build(self):
        self.node(fail=["build|snakeoil pair removed"])
        self.assert_failed_cleanly(self.run_it()[0], "build (snakeoil)")

    def test_failing_validate_publishes_nothing(self):
        self.node(fail=["build|systemd-analyze verify"])
        self.assert_failed_cleanly(self.run_it()[0], "validate (hello-ct UnitIsValid)")

    def test_a_parent_whose_hash_isnt_the_index_one_fails_before_any_container(self):
        self.parent["sha512"] = "0" * 128
        self.node(cts={})
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at setup (parent)", self.posts[-1][1])
        self.assertIn("isn't the index's", self.posts[-1][1])
        self.assertNotIn("hello-ct", self.state(), "not recorded: backed off, then fetched again")
        self.assertFalse(os.path.exists(os.path.join(pk.VZTMPL_DIR, self.parent["file"])), "the bad copy deleted")
        self.assertNotIn("pct create", self.calls())

    def test_a_failing_export_fails_the_build(self):
        self.node(tar_fail=True)
        self.assert_failed_cleanly(self.run_it()[0], "build")
        self.assertIn("Permission denied", self.posts[-1][1])

    def test_a_container_that_doesnt_get_its_network_fails_boot(self):
        self.node(fail=["build|ip -4 route show | grep -q '^default '"])
        self.assert_failed_cleanly(self.run_it()[0], "boot")

    def test_a_step_that_runs_out_of_time_aborts(self):
        step = self.tree["components"]["hello-ct"]["1.0.0"]["phases"][0]["steps"][2]
        self.assertEqual(step["name"], "Page")
        step["timeoutSeconds"] = 1
        self.node(hang=["> '/var/www/hello/index.html'"])
        self.assert_failed_cleanly(self.run_it()[0], "build (hello-ct Page)")
        self.assertIn("timed out", self.posts[-1][1])

    def test_test_secrets_go_into_the_test_container_on_stdin(self):
        with open(os.path.join(self.secrets, "tok"), "w", encoding="utf-8") as f:
            f.write("NOT-A-REAL-TOKEN\n")
        self.tree["pipelines"]["hello-ct"]["testSecrets"] = ["tok"]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.node()["files"], {"/run/pvebakery/secrets/tok": "NOT-A-REAL-TOKEN\n"})
        self.assertNotIn("NOT-A-REAL-TOKEN", self.calls() + out, "never an argument or a log line")

    def test_leftover_containers_are_destroyed_only_if_tagged(self):
        self.node(cts={"9900": {"name": "bake-hello-ct-1-build", "tags": "pvebakery-build", "status": "running",
                                "rootfs": "local-zfs:subvol-9900-disk-0,size=4G"}},
                  others=[{"type": "lxc", "vmid": 9901, "node": "elsewhere", "tags": "", "name": "not-ours"}])
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertIn("pct unlock 9900", c)
        self.assertIn("pct destroy 9900 --purge 1 --destroy-unreferenced-disks 1", c)
        self.assertNotIn("destroy 9901", c)
        with self.assertRaises(RuntimeError):
            pk.destroy_ct("node4", 9901, pk.Log(os.path.join(self.d, "logs", "x")))

    def test_stopped_by_systemd_destroys_the_containers(self):
        self.node(sigterm_on="systemd-analyze verify")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertEqual(self.node()["cts"], {})
        self.assertEqual(self.state()["hello-ct"]["failed"]["stage"], "stopped signal 15")

    def test_cron_files_that_cant_be_written_back_fail_the_test_stage(self):
        self.node(cron_fail="disk-subvol-99")
        rc, _ = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("failed at test (create)", self.posts[-1][1])
        self.assertIn("the image's cron and shadow files not written back: exit 2", self.posts[-1][1])
        self.assertEqual(self.node()["cts"], {}, "destroyed")

    def test_an_image_without_cron_or_shadow_files_writes_none_back(self):
        self.node(image_names="./\n./etc/\n./etc/cron.d/\n./etc/cron.daily/apt\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("cron_restored", self.node(), "no extract at all")

    def test_an_images_shadow_file_goes_back_only_with_root_locked(self):
        """An image that sets a root password never unlocks root: pct create's locked entry stays."""
        rest = ":20803:0:99999:7:::"
        for entry in (f"root:$6$salt$hash{rest}", f"root:{rest}", f"root:!*{rest}", f"xroot:*{rest}",
                      f"root:$6$salt$hash{rest}\nroot:*{rest}", f"root:*{rest}\nroot:$6$salt$hash{rest}"):
            with self.subTest(entry):
                self.node(image_shadow="daemon:*:20803:0:99999:7:::\n" + entry + "\n", cron_restored=[])
                rc, out = self.run_it()
                self.assertEqual(rc, 0, out)
                (_, names), = self.node()["cron_restored"]
                self.assertEqual(names, ["./etc/crontab", "./etc/cron.d/e2scrub_all"])
                self.assertIn("root's entry in the image's /etc/shadow isn't `*`", out)
                self.assertIn("written back over pct create's (./etc/crontab ./etc/cron.d/e2scrub_all)", out)
                self.assertNotIn("$6$salt", out, "the hash is never logged")

    def test_a_cron_file_name_with_a_backslash_is_left_out(self):
        self.node(image_names="./etc/\n./etc/crontab\n./etc/cron.d/\n./etc/cron.d/a\\b\n./etc/cron.d/ok\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        (_, names), = self.node()["cron_restored"]
        self.assertEqual(names, ["./etc/crontab", "./etc/cron.d/ok"])

    def test_an_image_that_keeps_ssl_cert_skips_its_snakeoil_pair(self):
        """ssl-cert still in the image's package list (the purge kept it): the baseline skips the snakeoil certificate
        and key every guest's first boot replaces, by name (their hash link by its target: the tests below); a CA's
        hash link stays; without ssl-cert (the default), neither."""
        self.node(packages="base-files 13.8\nssl-cert 1.1.3\npostfix 3.10.4-1\n")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.d, "lib", "images", "hello-ct", "1.0.0-1.json"), encoding="utf-8") as f:
            skip = json.load(f)["baseline"]["skip"]
        for p in pk.BASELINE_SKIP_SNAKEOIL:
            self.assertIn(p, skip)
        self.assertFalse(pk.match_skip("/etc/ssl/certs/0123abcd.0", skip), "a CA's hash link stays audited")
        self.assertEqual(pk.baseline_skip({"parent": "debian-13-standard"}, False, ["base-files 13.8"]),
                         pk.baseline_skip({"parent": "debian-13-standard"}, False), "no ssl-cert: unchanged")
        self.assertEqual(pk.baseline_skip({"parent": "ubuntu-24.04-server-cloudimg"}, True, ["ssl-cert 1.1.2"]),
                         pk.BASELINE_SKIP, "a VM's: no Proxmox create, nothing replaced")
        self.assertFalse(pk.match_skip("/etc/ssl/certs/ssl-cert-snakeoil.pem",
                                       pk.baseline_skip({"parent": "debian-13-standard"}, False, ["ssl-certx 1"])))

    # The image's snakeoil hash link (relative target, as a rehash makes it, and absolute), beside a CA's hash link, a
    # file named like a hash link, a snakeoil link one directory down, one elsewhere in /etc, one not named like a hash
    # link, and a record that isn't a symlink but carries the target (only a symlink's target counts).
    SSL_LINKS = ("l 777 0 0\0/etc/ssl/certs/fe176d71.0\0ssl-cert-snakeoil.pem\0"
                 "l 777 0 0\0/etc/ssl/certs/fe176d71.1\0/etc/ssl/certs/ssl-cert-snakeoil.pem\0"
                 "l 777 0 0\0/etc/ssl/certs/0123abcd.0\0ca.pem\0"
                 "f 644 0 0\0/etc/ssl/certs/0badf00d.0\0\0"
                 "l 777 0 0\0/etc/ssl/certs/sub/fe176d71.0\0ssl-cert-snakeoil.pem\0"
                 "l 777 0 0\0/etc/fe176d71.0\0ssl-cert-snakeoil.pem\0"
                 "l 777 0 0\0/etc/ssl/certs/0123abcd.1\0../ssl-cert-snakeoil.pem\0"
                 "l 777 0 0\0/etc/ssl/certs/foo.pem\0ssl-cert-snakeoil.pem\0"
                 "f 644 0 0\0/etc/ssl/certs/abcdef01.0\0ssl-cert-snakeoil.pem\0")

    def baseline_of_hello_ct(self):
        """(header lines, metadata records, the manifest's baseline entry) of hello-ct's image."""
        with open(os.path.join(pk.LIB, "baselines", "img-hello-ct-1.0.0-1.files.gz"), "rb") as f:
            head, _, meta = gzip.decompress(f.read()).partition(b"\n# meta\n")
        with open(os.path.join(self.d, "lib", "images", "hello-ct", "1.0.0-1.json"), encoding="utf-8") as f:
            return head.split(b"\n"), pk.meta_records(meta), json.load(f)["baseline"]

    def test_an_image_that_keeps_ssl_cert_skips_the_snakeoil_hash_link_by_its_target(self):
        """ssl-cert kept: a symlink directly in /etc/ssl/certs whose target is the snakeoil certificate (its hash link,
        whose name changes with every guest's new certificate) is left out of the baseline, and the rule is recorded
        in the baseline and the manifest; a CA's hash link, a file, and a snakeoil link anywhere else stay."""
        self.node(packages="base-files 13.8\nssl-cert 1.1.3\npostfix 3.10.4-1\n", baseline_meta=self.SSL_LINKS)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        head, records, manifest = self.baseline_of_hello_ct()
        paths = [p for _, p, _ in records]
        self.assertNotIn(b"/etc/ssl/certs/fe176d71.0", paths, "the relative snakeoil hash link is skipped")
        self.assertNotIn(b"/etc/ssl/certs/fe176d71.1", paths, "and the absolute one")
        for p in (b"/etc/ssl/certs/0123abcd.0", b"/etc/ssl/certs/0badf00d.0", b"/etc/ssl/certs/sub/fe176d71.0",
                  b"/etc/fe176d71.0", b"/etc/ssl/certs/0123abcd.1", b"/etc/ssl/certs/foo.pem",
                  b"/etc/ssl/certs/abcdef01.0"):
            self.assertIn(p, paths, f"{p} stays audited")
        want = " ".join(pk.BASELINE_SKIP_LINKS_SNAKEOIL)
        self.assertIn(f"# skip-link: {want}".encode(), head)
        self.assertEqual(manifest["skipLinks"], list(pk.BASELINE_SKIP_LINKS_SNAKEOIL))

    def test_an_image_without_ssl_cert_audits_every_hash_link(self):
        """ssl-cert purged (the default): no link skip, so a snakeoil hash link left behind would be drift; the
        baseline's skip-link line is empty and the manifest's list too."""
        self.node(packages="base-files 13.8\n", baseline_meta=self.SSL_LINKS)
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        head, records, manifest = self.baseline_of_hello_ct()
        self.assertIn(b"/etc/ssl/certs/fe176d71.0", [p for _, p, _ in records])
        self.assertIn(b"# skip-link:", head, "a header line of its own, empty: no trailing space")
        self.assertEqual(manifest["skipLinks"], [])
        self.assertEqual(pk.baseline_skip_links(True, ["ssl-cert 1.1.2"]), (), "a VM's: no Proxmox create")

    def test_a_link_skip_matches_only_a_symlink_with_that_exact_target(self):
        rules = pk.BASELINE_SKIP_LINKS_SNAKEOIL
        self.assertTrue(pk.match_skip_link("/etc/ssl/certs/fe176d71.0", "ssl-cert-snakeoil.pem", rules))
        self.assertTrue(pk.match_skip_link("/etc/ssl/certs/fe176d71.0", "/etc/ssl/certs/ssl-cert-snakeoil.pem", rules))
        for path, target in (("/etc/ssl/certs/fe176d71.0", "x/ssl-cert-snakeoil.pem"),
                             ("/etc/ssl/certs/fe176d71.0", "ssl-cert-snakeoil.pem.evil"),
                             ("/etc/ssl/certs/a/b", "ssl-cert-snakeoil.pem"),
                             ("/etc/ssl/certs/foo.pem", "ssl-cert-snakeoil.pem"),
                             ("/etc/ssl/certsx", "ssl-cert-snakeoil.pem")):
            self.assertFalse(pk.match_skip_link(path, target, rules), (path, target))

    def test_the_ssl_cert_purge_keeps_it_when_another_package_needs_it(self):
        """purge_ssl_cert() under bash with a fake dpkg-query and apt-get: purges ssl-cert alone; keeps it (exit 0,
        said, nothing purged) when the simulation would remove another package; stops when the simulation fails;
        does nothing when ssl-cert isn't installed."""
        bindir = os.path.join(self.d, "fakebin")
        os.makedirs(bindir)
        log = os.path.join(self.d, "apt.log")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log)

        def fakes(status, sim, sim_rc=0):
            for name, body in (("dpkg-query", f"printf '%s' '{status}'\n"),
                               ("apt-get", 'echo "$*" >> "$FAKE_LOG"\n'
                                           f'case "$*" in *" -s "*|-s*) printf \'{sim}\'; exit {sim_rc};; esac\n')):
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(bindir, name), 0o755)
            if os.path.exists(log):
                os.remove(log)
            script = pk.purge_ssl_cert().replace("find /", "true /").replace("rm -f /", "true /").replace("rmdir /",
                                                                                                         "true /")
            # the older prefixes' drop-ins: looked for under an empty directory of the test's, never the host's /etc
            script = script.replace("for f in /etc/", f"for f in {self.d}/none/etc/")
            self.assertNotIn(" /etc/systemd/system/ssl-cert.service.d/*", script, "no host path left to remove")
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
            ran = ""
            if os.path.exists(log):
                with open(log, encoding="utf-8") as f:
                    ran = f.read()
            return r, ran
        r, ran = fakes("install ok installed", "Purg ssl-cert [1.1.3]\\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("purge -y -q ssl-cert", ran)
        self.assertIn("ssl-cert purged", r.stdout)
        r, ran = fakes("install ok installed", "Purg ssl-cert [1.1.3]\\nPurg postfix [3.10.4-1]\\n")
        self.assertEqual(r.returncode, 0, "kept, not failed: the baseline skips its pair instead")
        self.assertIn("ssl-cert kept: purging it would also remove postfix;", r.stdout)
        self.assertNotIn("-y -q", ran, "nothing purged")
        r, ran = fakes("install ok installed", "E: broken\\n", sim_rc=100)
        self.assertEqual(r.returncode, 100, "a failed simulation stops the step")
        self.assertNotIn("-y -q", ran)
        r, ran = fakes("deinstall ok config-files", "")
        self.assertEqual((r.returncode, ran), (0, ""), "not installed: nothing asked of apt")

    def test_the_ssl_cert_purge_takes_a_parents_drop_in_with_it(self):
        """A parent image built here may hold ssl-cert.service's <unit_prefix>-early.conf: purged, ssl-cert takes it
        with it (named from naming.unit_prefix at the call), and its directory when nothing else is in it; another
        drop-in there stays. One under an older prefix goes only if it's byte for byte SSL_CERT_EARLY (pvebakery's);
        an edited one, a link to it or an empty one stays. Kept, the drop-in stays too."""
        def purge(prefix, files, sim="Purg ssl-cert [1.1.3]\\n"):
            root = os.path.join(self.d, f"root-{len(os.listdir(self.d))}")
            bindir = os.path.join(root, "fakebin")
            dropins = os.path.join(root, "etc/systemd/system/ssl-cert.service.d")
            os.makedirs(bindir)
            os.makedirs(dropins)
            for f in files:
                if isinstance(files, dict) and files[f].startswith("->"):
                    os.symlink(files[f][2:], os.path.join(dropins, f))
                    continue
                with open(os.path.join(dropins, f), "w", encoding="utf-8") as fh:
                    fh.write(files[f] if isinstance(files, dict) else "")
            for name, body in (("dpkg-query", "printf '%s' 'install ok installed'\n"),
                               ("apt-get", f'case "$*" in *" -s "*|-s*) printf \'{sim}\';; esac\n')):
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(bindir, name), 0o755)
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
            with mock.patch.object(pk, "UNIT_PREFIX", prefix):
                script = pk.purge_ssl_cert().replace(" /etc/", f" {root}/etc/")
            self.assertNotIn("@SSL_CERT_", script, "no placeholder left")
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r, dropins
        r, dropins = purge("pvebakery", ["pvebakery-early.conf"])
        self.assertIn("ssl-cert purged", r.stdout)
        self.assertFalse(os.path.lexists(dropins), "the drop-in and its emptied directory go")
        r, dropins = purge("kt-units", ["kt-units-early.conf", "pvebakery-early.conf", "local.conf"])
        self.assertEqual(sorted(os.listdir(dropins)), ["local.conf", "pvebakery-early.conf"],
                         "only <unit_prefix>-early.conf goes; the directory stays while something is in it")
        ours = pk.SSL_CERT_EARLY
        target = os.path.join(self.d, "ours.conf")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(ours)
        r, dropins = purge("kt-units", {"kt-units-early.conf": ours, "pvebakery-early.conf": ours,
                                        "old-early.conf": ours + "TimeoutStartSec=5min\n",
                                        "link-early.conf": "->" + target, "empty-early.conf": "", "local.conf": ours})
        self.assertEqual(sorted(os.listdir(dropins)), ["empty-early.conf", "link-early.conf", "local.conf",
                                                       "old-early.conf"],
                         "an older prefix's unchanged drop-in goes; an edited one, a link, another name stay")
        r, dropins = purge("pvebakery", {"old-early.conf": ours})
        self.assertFalse(os.path.lexists(dropins), "the older prefix's alone: it goes, and the emptied directory")
        r, dropins = purge("pvebakery", ["pvebakery-early.conf"],
                           sim="Purg ssl-cert [1.1.3]\\nPurg postfix [3.10.4-1]\\n")
        self.assertIn("ssl-cert kept", r.stdout)
        self.assertEqual(os.listdir(dropins), ["pvebakery-early.conf"], "ssl-cert kept: its drop-in stays")

    def test_the_ssl_cert_purge_takes_the_snakeoil_hash_links_with_it(self):
        """purge_ssl_cert()'s find against a fake root holding real symlinks: a hash link in /etc/ssl/certs whose
        target ends in ssl-cert-snakeoil.pem (relative or absolute) goes, with the pair; a CA's link, a CA file and a
        snakeoil link one level down stay."""
        root = os.path.join(self.d, "purge-links")
        bindir = os.path.join(root, "fakebin")
        for d in ("etc/ssl/certs/sub", "etc/ssl/private", "fakebin"):
            os.makedirs(os.path.join(root, d))
        for f in ("etc/ssl/certs/ssl-cert-snakeoil.pem", "etc/ssl/private/ssl-cert-snakeoil.key",
                  "etc/ssl/certs/ca.pem"):
            open(os.path.join(root, f), "w").close()
        for name, target in (("etc/ssl/certs/39640961.0", "ssl-cert-snakeoil.pem"),
                             ("etc/ssl/certs/39640961.1", "/etc/ssl/certs/ssl-cert-snakeoil.pem"),
                             ("etc/ssl/certs/0123abcd.0", "ca.pem"),
                             ("etc/ssl/certs/sub/39640961.0", "ssl-cert-snakeoil.pem")):
            os.symlink(target, os.path.join(root, name))
        for name, body in (("dpkg-query", "printf '%s' 'install ok installed'\n"),
                           ("apt-get", 'case "$*" in *" -s "*|-s*) printf \'Purg ssl-cert [1.1.3]\\n\';; esac\n')):
            with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(os.path.join(bindir, name), 0o755)
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
        script = pk.purge_ssl_cert().replace(" /etc/", f" {root}/etc/")   # -lname's pattern stays as it is
        self.assertIn("-lname '*ssl-cert-snakeoil.pem' -delete", script)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ssl-cert purged", r.stdout)
        for f in ("etc/ssl/certs/39640961.0", "etc/ssl/certs/39640961.1", "etc/ssl/certs/ssl-cert-snakeoil.pem",
                  "etc/ssl/private/ssl-cert-snakeoil.key"):
            self.assertFalse(os.path.lexists(os.path.join(root, f)), f)
        for f in ("etc/ssl/certs/0123abcd.0", "etc/ssl/certs/ca.pem", "etc/ssl/certs/sub/39640961.0"):
            self.assertTrue(os.path.lexists(os.path.join(root, f)), f)

    def strip_snakeoil(self, status="install ok installed", enabled="enabled"):
        """STRIP_SNAKEOIL under bash against a fake root (its /etc paths moved under it) holding the snakeoil pair,
        its hash links (relative and absolute), a CA's link, a snakeoil link one level down, Proxmox's unit with its
        wants link and another unit's; a fake dpkg-query answering <status> and systemctl is-enabled <enabled>.
        Returns (result, root)."""
        root = os.path.join(self.d, f"root-{len(os.listdir(self.d))}")
        bindir = os.path.join(root, "fakebin")
        for d in ("etc/ssl/certs/sub", "etc/ssl/private", "etc/systemd/system/first-boot-complete.target.wants",
                  "fakebin"):
            os.makedirs(os.path.join(root, d))
        for f in ("etc/ssl/certs/ssl-cert-snakeoil.pem", "etc/ssl/private/ssl-cert-snakeoil.key",
                  "etc/ssl/certs/ca.pem", "etc/systemd/system/proxmox-regenerate-snakeoil.service"):
            open(os.path.join(root, f), "w").close()
        for name, target in (("etc/ssl/certs/39640961.0", "ssl-cert-snakeoil.pem"),
                             ("etc/ssl/certs/39640961.1", "/etc/ssl/certs/ssl-cert-snakeoil.pem"),
                             ("etc/ssl/certs/0123abcd.0", "ca.pem"),
                             ("etc/ssl/certs/sub/39640961.0", "ssl-cert-snakeoil.pem"),
                             ("etc/systemd/system/first-boot-complete.target.wants/proxmox-regenerate-snakeoil.service",
                              "/etc/systemd/system/proxmox-regenerate-snakeoil.service")):
            os.symlink(target, os.path.join(root, name))
        for name, body in (("dpkg-query", f"printf '%s' '{status}'\n"),
                           ("systemctl", f'[ "$1" = is-enabled ] && echo {enabled}\n')):
            with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(os.path.join(bindir, name), 0o755)
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
        # Paths moved under the fake root; a link target -lname matches stays as the image writes it.
        script = pk.strip_snakeoil().replace(" /etc/", f" {root}/etc/").replace(f"-lname {root}/etc/", "-lname /etc/")
        self.assertIn("-lname /etc/ssl/certs/ssl-cert-snakeoil.pem", script)
        # Under umask 077: the drop-in's 0644 and its directory's 0755 are the script's own chmods, not the umask.
        return subprocess.run(["bash", "-c", "umask 077\n" + script], capture_output=True, text=True, timeout=30,
                              env=env), root

    def test_the_snakeoil_pair_leaves_an_image_whose_ssl_cert_makes_its_own(self):
        """ssl-cert kept and its own ssl-cert.service enabled (Ubuntu's): the pair, its hash links in /etc/ssl/certs
        (relative or absolute target) and Proxmox's unit with its wants link leave the image, so no guest's create
        installs Proxmox's unit and no image holds a key; a CA's link and a link one level down stay. Without an
        enabled ssl-cert.service, or without ssl-cert, nothing changes."""
        r, root = self.strip_snakeoil()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("snakeoil pair removed from the image", r.stdout)
        self.assertIn("ssl-cert.service.d/pvebakery-early.conf written", r.stdout)
        gone = ("etc/ssl/certs/ssl-cert-snakeoil.pem", "etc/ssl/private/ssl-cert-snakeoil.key",
                "etc/ssl/certs/39640961.0", "etc/ssl/certs/39640961.1",
                "etc/systemd/system/proxmox-regenerate-snakeoil.service",
                "etc/systemd/system/first-boot-complete.target.wants")
        for f in gone:
            self.assertFalse(os.path.lexists(os.path.join(root, f)), f)
        for f in ("etc/ssl/certs/0123abcd.0", "etc/ssl/certs/ca.pem", "etc/ssl/certs/sub/39640961.0"):
            self.assertTrue(os.path.lexists(os.path.join(root, f)), f)
        for kw in ({"enabled": "disabled"}, {"enabled": ""}, {"status": "deinstall ok config-files"}):
            r, root = self.strip_snakeoil(**kw)
            self.assertEqual(r.returncode, 0, r.stderr)
            for f in gone:
                self.assertTrue(os.path.lexists(os.path.join(root, f)), (kw, f))
            self.assertFalse(os.path.lexists(os.path.join(root, "etc/systemd/system/ssl-cert.service.d")), kw)
            self.assertNotIn("written", r.stdout)
            if "enabled" in kw:
                self.assertIn("snakeoil pair kept: no enabled ssl-cert.service", r.stdout)

    def test_the_snakeoil_step_orders_ssl_cert_before_every_ordinary_service(self):
        """Where the pair leaves the image, a drop-in named for naming.unit_prefix goes in, 0644, so the guest's
        ssl-cert.service makes its pair between sysinit.target (/tmp emptied, file systems up) and basic.target
        (which every service with default dependencies waits for), with a start timeout, and is stopped at shutdown
        as before. Where the pair stays (no enabled ssl-cert.service, or no ssl-cert), no drop-in."""
        r, root = self.strip_snakeoil()
        self.assertEqual(r.returncode, 0, r.stderr)
        path = os.path.join(root, "etc/systemd/system/ssl-cert.service.d/pvebakery-early.conf")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(text, "[Unit]\nDefaultDependencies=no\nAfter=sysinit.target\n"
                         "Before=basic.target shutdown.target\nConflicts=shutdown.target\n"
                         "\n[Service]\nTimeoutStartSec=2min\n")
        # Each key in the section systemd reads it from (a key in the wrong one is ignored with a warning).
        sections, section = {}, None
        for line in text.splitlines():
            if line.startswith("["):
                section = line
            elif line:
                sections[line.split("=", 1)[0]] = section
        self.assertEqual(sections, {"DefaultDependencies": "[Unit]", "After": "[Unit]", "Before": "[Unit]",
                                    "Conflicts": "[Unit]", "TimeoutStartSec": "[Service]"})
        self.assertEqual(os.stat(path).st_mode & 0o7777, 0o644)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o7777, 0o755, "the directory too, under umask 077")
        self.assertNotIn("@SSL_CERT_", pk.strip_snakeoil(), "no placeholder left")
        for kw in ({"enabled": "disabled"}, {"status": "deinstall ok config-files"}):
            r, root = self.strip_snakeoil(**kw)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.lexists(os.path.join(root, "etc/systemd/system/ssl-cert.service.d")), kw)

    def test_the_snakeoil_step_runs_after_the_components_and_before_the_seal(self):
        """A container build runs STRIP_SNAKEOIL after its last component step and right before the seal, with no
        restart between: nothing makes the pair again before the image is taken."""
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        build = self.scripts("build")
        strip = build.index(pk.strip_snakeoil())
        self.assertGreater(strip, max(k for k, sc in enumerate(build) if "systemctl enable hello.service" in sc))
        self.assertIn("rm -f /etc/ssh/ssh_host_*", build[strip + 1], "the seal comes next")

    def test_a_reboot_step_waits_for_the_container(self):
        comp = self.tree["components"]["hello-ct"]["1.0.0"]
        comp["phases"][0]["steps"].append({"name": "Restart", "action": "Reboot", "inputs": {}})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        build = self.scripts("build")
        i = next(k for k, sc in enumerate(build) if "systemctl enable hello.service" in sc)
        self.assertIn("systemctl is-system-running --wait", build[i + 1], "up again before the next step")
        self.assertIn("pct reboot", self.calls())
