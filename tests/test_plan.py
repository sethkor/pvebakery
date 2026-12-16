"""The dependency sources (pvebakery.upstream: each index parsed, versions checked, a task's polls inside its time
limit), the dry run's plan (what each pipeline would build and why), and the CLI's check and dry run, run as a
process (bin/pvebakery) against the fixture tree."""
import dataclasses
import datetime
import glob
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import NOW, SOURCES, pk

EXAMPLE_CONFIG = os.path.join(bakery.REPO, "examples", "pvebakery.yaml")
RUNNER_ASSET = "actions-runner-linux-x64-{version}.tar.gz"   # the github-runner source's asset


class Sources(unittest.TestCase):
    def test_debian_cloud_newest_dated_build_never_daily_or_latest(self):
        idx = ('<a href="20261001-2618/">x</a><a href="20261015-2632/">x</a>'
               '<a href="daily/">x</a><a href="latest/">x</a>')
        self.assertEqual(pk.parse_cloud_index(idx, pk.BUILTIN["debian-13-genericcloud"].build_re), "20261015-2632")
        with self.assertRaises(ValueError):
            pk.parse_cloud_index('<a href="daily/">x</a><a href="latest/">x</a>',
                                 pk.BUILTIN["debian-13-genericcloud"].build_re)

    def test_sha512sums(self):
        f = "debian-13-genericcloud-amd64-20261015-2632.qcow2"
        sums = f"{'a' * 128}  {f}.json\n{'b' * 128}  {f}\n"
        self.assertEqual(pk.parse_sums(sums, f, "sha512"), "b" * 128)
        with self.assertRaises(ValueError):
            pk.parse_sums(sums, "other.qcow2", "sha512")

    def test_sums_by_algorithm(self):
        f = "noble-server-cloudimg-amd64.img"
        sums = f"{'a' * 128}  {f}\n{'b' * 64} *{f}\n"
        self.assertEqual(pk.parse_sums(sums, f, "sha256"), "b" * 64, "sha256sum's binary-mode * allowed")
        self.assertEqual(pk.parse_sums(sums, f, "sha512"), "a" * 128)
        with self.assertRaisesRegex(ValueError, "no sha256"):
            pk.parse_sums(f"{'c' * 128}  {f}\n", f, "sha256")

    def test_ubuntu_cloud_parent_from_its_descriptor(self):
        """Ubuntu's: release-<build> folders (a .N point release the newer, never release/), the same .img in each,
        SHA256SUMS with sha256sum's binary-mode *; cached as a .qcow2 named for its build."""
        p = pk.BUILTIN["ubuntu-24.04-server-cloudimg"]
        img = "ubuntu-24.04-server-cloudimg-amd64.img"
        pages = {p.index: '<a href="release-20260926/">x</a><a href="release-20261017/">x</a>'
                          '<a href="release-20261017.1/">x</a><a href="release/">x</a><a href="20261101/">x</a>',
                 f"{p.index}release-20261017.1/SHA256SUMS": f"{'c' * 64} *{img[:-4]}.manifest\n{'b' * 64} *{img}\n"}
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__):
            got = pk.resolve("ubuntu-24.04-server-cloudimg")
        self.assertEqual(got, {"version": "20261017.1", "file": "ubuntu-24.04-server-cloudimg-amd64-20261017.1.qcow2",
                               "url": f"{p.index}release-20261017.1/{img}", "sha256": "b" * 64})
        self.assertEqual(pk.parent_of_file(got["file"]).name, p.name)
        self.assertEqual(pk.parent_of_file("ubuntu-24.04-server-cloudimg-amd64-20261017.qcow2").name, p.name)
        for name in (img, "ubuntu-24.04-server-cloudimg-amd64-release.qcow2",
                     "ubuntu-24.04-server-cloudimg-amd64-20261017.img"):
            self.assertIsNone(pk.parent_of_file(name), name)

    def test_cloud_parent_from_its_descriptor(self):
        """The VM parent resolves from its descriptor: its index, its dated folder, its file name and SHA512SUMS."""
        p = pk.BUILTIN["debian-13-genericcloud"]
        f = "debian-13-genericcloud-amd64-20261015-2632.qcow2"
        pages = {p.index: '<a href="20261001-2618/">x</a><a href="20261015-2632/">x</a><a href="latest/">x</a>',
                 f"{p.index}20261015-2632/SHA512SUMS": f"{'b' * 128}  {f}\n"}
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__):
            got = pk.resolve("debian-13-genericcloud")
        self.assertEqual(got, {"version": "20261015-2632", "file": f, "url": f"{p.index}20261015-2632/{f}",
                               "sha512": "b" * 128})

    def test_a_parents_build_must_be_one_of_its_file_names(self):
        """A file the parent's file_re doesn't match could never be pruned or checked: refused at resolve."""
        p = pk.BUILTIN["debian-13-standard"]
        rows = [{"package": p.package, "version": "13.6-1", "sha512sum": "d" * 128,
                 "template": "debian-13-standard_13.6-1_amd64.tar.zst"}]
        odd = dataclasses.replace(p, file_re=re.compile(r"other_(.*)\.tar\.zst"))
        with mock.patch.object(pk, "pvesh_json", lambda *a: rows), \
                self.assertRaisesRegex(ValueError, "isn't one of its file names"):
            pk.resolve_parent(odd)

    def test_parent_files_and_kinds_come_from_the_descriptors(self):
        self.assertEqual(pk.PARENTS, {"debian-13-genericcloud": "vm", "debian-13-standard": "lxc",
                                      "ubuntu-24.04-server-cloudimg": "vm", "ubuntu-24.04-standard": "lxc"})
        self.assertEqual(pk.parent_of_file("debian-13-genericcloud-amd64-20261015-2632.qcow2").name,
                         "debian-13-genericcloud")
        self.assertEqual(pk.parent_of_file("debian-13-standard_13.10-1_amd64.tar.zst").name, "debian-13-standard")
        for f in ("ubuntu-24.04-standard_24.04-2_amd64.tar.zst", "ubuntu-24.04-standard_24.04-3.1_amd64.tar.zst"):
            self.assertEqual(pk.parent_of_file(f).name, "ubuntu-24.04-standard", f)
        for name in ("debian-13-standard_13.10-1_arm64.tar.zst", "debian-13-genericcloud-amd64-latest.qcow2",
                     "ubuntu-24.04-standard_26.04-1_amd64.tar.zst", "ubuntu-26.04-standard_26.04-1_amd64.tar.zst",
                     "img-hello-1.0.0-1.qcow2", "someone-elses.qcow2"):
            self.assertIsNone(pk.parent_of_file(name), name)
        for p in pk.BUILTIN.values():
            self.assertIn(p.checksum, pk.CHECKSUMS, p.name)
            if p.source == "pve-template":
                self.assertEqual(p.checksum, "sha512", f"{p.name}: pveam's index records only a sha512")
            self.assertEqual(p.family, "deb", p.name)
            self.assertEqual(pk.SECURITY[p.security].family, p.family, f"{p.name}: its security index's family")
        for s in pk.SECURITY.values():
            self.assertTrue(s.name.endswith("-security") and s.urls, s.name)
            for url in s.urls:
                self.assertRegex(url, r"^https://[^/]+/.+/Packages\.xz$", s.name)
            self.assertNotIn(s.name, pk.BUILTIN, "a security index's name is no parent's")
        for p in pk.BUILTIN.values():
            if p.scanner:
                self.assertEqual(pk.SCANNERS[p.scanner].family, p.family, f"{p.name}: its CVE scanner's family")
        for name in pk.SCANNERS:
            self.assertIn(name, pk.CVE_SCANS, f"{name}: a scanner with no implementation")

    def test_a_security_index_is_every_component_read_as_one(self):
        """Ubuntu's main and universe: one index, a package's newest version across them; a component that parses
        short (a format change) or can't be read fails the whole index, never "no fixes" for it."""
        import lzma

        def packages(rows):
            return lzma.compress("".join(f"Package: {p}\nVersion: {v}\n\n" for p, v in rows).encode())
        filler = [(f"pkg{i}", "1.0") for i in range(120)]
        main = [("bash", "5.2.21-2ubuntu4"), ("openssl", "3.0.13-0ubuntu3.4")] + [(f"m-{p}", v) for p, v in filler]
        universe = [("openssl", "3.0.13-0ubuntu3.5"), ("bash", "5.2.21-2ubuntu3")] + [(f"u-{p}", v) for p, v in filler]
        feed = pk.SECURITY["ubuntu-security"]
        self.assertEqual(len(feed.urls), 2)
        bodies = {feed.urls[0]: packages(main), feed.urls[1]: packages(universe)}
        opened = []

        def urlopen(req, timeout):
            opened.append(req.full_url)
            return io.BytesIO(bodies[req.full_url])
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch("urllib.request.urlopen", urlopen):
            index = pk.security_index("ubuntu-security")
            self.assertEqual(opened, list(feed.urls))
            self.assertEqual((index["bash"], index["openssl"], len(index)),
                             ("5.2.21-2ubuntu4", "3.0.13-0ubuntu3.5", 242))
            bodies[feed.urls[1]] = packages(universe[:5])
            with self.assertRaisesRegex(ValueError, "universe/binary-amd64/Packages.xz parsed to 5 packages"):
                pk.security_index("ubuntu-security")

    def test_no_updates_per_parent(self):
        """A Debian parent's step is NO_UPDATES, unchanged; Ubuntu's masks its own fetchers too and purges snapd,
        unless the recipe keeps it."""
        self.assertEqual(pk.no_updates("debian-13-genericcloud", {}), pk.NO_UPDATES)
        self.assertEqual(pk.no_updates("debian-13-standard", {"keepSnapd": False}), pk.NO_UPDATES)
        ubuntu = pk.no_updates("ubuntu-24.04-server-cloudimg", {})
        self.assertTrue(ubuntu.startswith(pk.NO_UPDATES), "apt's timers and unattended-upgrades as on Debian")
        for unit in ("motd-news.service", "update-notifier-download.service", "update-notifier-motd.service",
                     "ua-timer.service", "esm-cache.service", "apt-news.service"):
            self.assertRegex(ubuntu.replace("\\\n", " "), rf"systemctl mask [^\n]*{re.escape(unit)}", unit)
        self.assertIn("purge -y -q snapd", ubuntu)
        self.assertIn("would also remove", ubuntu, "a purge that takes other packages fails instead")
        kept = pk.no_updates("ubuntu-24.04-server-cloudimg", {"keepSnapd": True})
        self.assertNotIn("snapd", kept)
        self.assertEqual(pk.no_updates("ubuntu-24.04-server-cloudimg", {"keepSnapd": False}), ubuntu)

    def run_timers(self, script, timers, missing):
        """<script> (NO_UPDATES and what a distribution adds) under bash with fakes: a systemctl that, like the real
        one, disables nothing when one unit it's given isn't there (<missing>), a dpkg-query that finds nothing
        installed and an apt-get that fails, every one of <timers> starting with a wants link. Returns (what systemctl
        was asked, one "<verb> <unit>" per line; the wants links left)."""
        with tempfile.TemporaryDirectory() as d:
            bindir, etc = os.path.join(d, "fakebin"), os.path.join(d, "etc-systemd")
            wants = os.path.join(etc, "timers.target.wants")
            os.makedirs(bindir)
            os.makedirs(wants)
            for t in timers:
                os.symlink("/usr/lib/systemd/system/" + t, os.path.join(wants, t))
            log = os.path.join(d, "systemctl.log")
            open(log, "w").close()   # a script that never calls systemctl leaves it empty, not missing
            fakes = {"systemctl": ('#!/bin/sh\nverb=$1; shift\n[ "$1" = --now ] && shift\n'
                                   'if [ "$verb" = disable ]; then\n'
                                   f'  for u; do case " {" ".join(missing)} " in *" $u "*) exit 1;; esac; done\n'
                                   '  for u; do rm -f "$FAKE_ETC/timers.target.wants/$u"; done\nfi\n'
                                   'for u; do echo "$verb $u" >> "$FAKE_LOG"; done\n'),
                     "dpkg-query": "#!/bin/sh\nexit 1\n",
                     "apt-get": "#!/bin/sh\necho 'apt-get called' >&2\nexit 9\n"}
            for name, body in fakes.items():
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write(body)
                os.chmod(os.path.join(bindir, name), 0o755)
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log, FAKE_ETC=etc)
            script = script.replace("/etc/systemd/system", etc) \
                .replace("/etc/update-manager", os.path.join(d, "no-update-manager"))
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(log, encoding="utf-8") as f:
                return f.read().split("\n"), os.listdir(wants)

    def test_apts_timers_are_each_disabled_and_masked(self):
        """NO_UPDATES alone, a Debian parent's whole step: apt's timers each disabled and masked, so a launched
        guest's first boot, which applies systemd's presets, can't enable them again (Debian 13's container template
        did, 2026-12-14); a missing one (apt-listchanges, where it isn't installed) doesn't keep the others enabled;
        no wants link left; their services masked."""
        timers = ("apt-daily.timer", "apt-daily-upgrade.timer", "apt-listchanges.timer")
        ran, left = self.run_timers(pk.no_updates("debian-13-standard", {}), timers, ("apt-listchanges.timer",))
        for t in timers:
            self.assertIn(f"mask {t}", ran, "masked, so a first boot's presets leave it off")
            self.assertEqual(f"disable {t}" in ran, t != "apt-listchanges.timer", t)
        for s in ("apt-daily.service", "apt-daily-upgrade.service"):
            self.assertIn(f"mask {s}", ran)
        self.assertEqual(left, [], "no wants link left, the missing unit's included")

    def test_ubuntus_timers_are_each_disabled_and_masked(self):
        """An Ubuntu parent's step (NO_UPDATES and NO_UPDATES_UBUNTU): a missing unit (Proxmox's container template
        has no update-notifier or fwupd) doesn't keep the others enabled; every timer, apt's included, is masked so a
        first boot's presets can't enable it again; and no wants link is left, even one of a unit disable couldn't
        find."""
        timers = ("apt-daily.timer", "apt-daily-upgrade.timer", "motd-news.timer", "update-notifier-download.timer",
                  "update-notifier-motd.timer", "ua-timer.timer", "fwupd-refresh.timer")
        missing = ("update-notifier-download.timer", "update-notifier-motd.timer", "fwupd-refresh.timer")
        ran, left = self.run_timers(pk.no_updates("ubuntu-24.04-standard", {}), timers, missing)
        for t in timers:
            self.assertIn(f"mask {t}", ran, "masked, so a first boot's presets leave it off")
            self.assertEqual(f"disable {t}" in ran, t not in missing, t)
        self.assertEqual(left, [], "no wants link left, the missing units' included")

    def test_keep_auto_updates(self):
        """keepAutoUpdates: true keeps the parent's own updates: no purge of unattended-upgrades, no timer or fetcher
        touched, no release prompt changed; the step says so, and snapd is still purged unless keepSnapd."""
        for parent in ("debian-13-genericcloud", "debian-13-standard", "ubuntu-24.04-standard"):
            self.assertEqual(pk.no_updates(parent, {"keepAutoUpdates": True}), pk.KEEP_AUTO_UPDATES, parent)
        kept = pk.no_updates("ubuntu-24.04-server-cloudimg", {"keepAutoUpdates": True})
        self.assertTrue(kept.startswith(pk.KEEP_AUTO_UPDATES))
        for word in ("unattended-upgrades", "systemctl", "Prompt=never"):
            self.assertNotIn(word, kept)
        self.assertIn("purge -y -q snapd", kept, "snapd is keepSnapd's to keep")
        self.assertEqual(pk.no_updates("ubuntu-24.04-server-cloudimg", {"keepAutoUpdates": True, "keepSnapd": True}),
                         pk.KEEP_AUTO_UPDATES)
        self.assertEqual(pk.no_updates("debian-13-standard", {"keepAutoUpdates": False}), pk.NO_UPDATES)
        ran, _ = self.run_timers(kept.replace(pk.PURGE_SNAPD, ""), ("apt-daily.timer",), ())
        self.assertEqual(ran, [""], "nothing asked of systemctl")

    def run_hold_apt(self, busy=None, jobs=0, missing=(), unmaskable=()):
        """TEST_HOLD_APT under bash with fakes: a systemctl whose `stop` of a unit in <missing> fails (`mask` of one
        succeeds, as real systemd's makes the /dev/null link for a unit that doesn't exist), whose `mask` of a unit in
        <unmaskable> fails (as a real one does when a unit file of its own sits in /etc/systemd/system), whose
        apt service <s> reads as activating for the next busy[s] checks ("forever": always), and whose list-jobs shows
        a queued apt-daily.service start for the next <jobs> calls; a sleep that returns at once. Returns (exit code,
        stdout, stderr, what systemctl was asked, one line per call)."""
        with tempfile.TemporaryDirectory() as d:
            bindir = os.path.join(d, "fakebin")
            os.makedirs(bindir)
            for s, n in (busy or {}).items():
                with open(os.path.join(d, "busy-" + s), "w", encoding="utf-8") as f:
                    f.write(str(n))
            with open(os.path.join(d, "jobs"), "w", encoding="utf-8") as f:
                f.write(str(jobs))
            log = os.path.join(d, "systemctl.log")
            open(log, "w").close()
            fakes = {"systemctl": ('#!/bin/sh\necho "$*" >> "$FAKE_LOG"\n'
                                   'case "$1" in\n'
                                   f'  stop) case " {" ".join(missing)} " in *" $2 "*) exit 5;; esac ;;\n'
                                   f'  mask) case " {" ".join(unmaskable)} " in *" $2 "*) exit 1;; esac ;;\n'
                                   '  show) f="$FAKE_DIR/busy-$5"; n=$(cat "$f" 2>/dev/null || echo 0)\n'
                                   '    if [ "$n" = forever ]; then echo activating\n'
                                   '    elif [ "$n" -gt 0 ]; then echo $((n - 1)) > "$f"; echo activating\n'
                                   '    else echo inactive; fi ;;\n'
                                   '  list-jobs) n=$(cat "$FAKE_DIR/jobs")\n'
                                   '    if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_DIR/jobs"\n'
                                   '      echo "  42 apt-daily.service start waiting"; fi ;;\n'
                                   'esac\n'),
                     "sleep": "#!/bin/sh\nexit 0\n"}
            for name, body in fakes.items():
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write(body)
                os.chmod(os.path.join(bindir, name), 0o755)
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log, FAKE_DIR=d)
            r = subprocess.run(["bash", "-c", pk.TEST_HOLD_APT], capture_output=True, text=True, timeout=30, env=env)
            with open(log, encoding="utf-8") as f:
                return r.returncode, r.stdout, r.stderr, [x for x in f.read().split("\n") if x]

    def test_hold_apt_stops_the_timers_and_waits_for_a_run(self):
        """The test instance's hold (keepAutoUpdates: true): apt's timers each stopped, a missing one not keeping the
        others running, before anything is checked, and masked so a test phase's Reboot can't start them again
        (only in the test instance; never disabled); a run in progress, or one queued, is waited for, never stopped
        mid-dpkg."""
        timers = ("apt-daily.timer", "apt-daily-upgrade.timer", "apt-listchanges.timer")
        code, out, err, ran = self.run_hold_apt(busy={"apt-daily-upgrade.service": 3},
                                                missing=("apt-listchanges.timer",),
                                                unmaskable=("apt-daily-upgrade.timer",))
        self.assertEqual(code, 0, err)
        self.assertEqual(ran[:6], [x for t in timers for x in (f"stop {t}", f"mask {t}")],
                         "every timer stopped and masked first, one at a time")
        self.assertIn("couldn't mask apt-daily-upgrade.timer (a unit file of its own in /etc?): stopped only", out,
                      "a mask that fails is said, and doesn't stop the step")
        self.assertFalse(any(x.startswith("disable") for x in ran), "never disabled")
        self.assertFalse(any(x.startswith("mask apt-daily") and x.endswith(".service") for x in ran),
                         "the services aren't masked: a run in progress is waited for")
        self.assertFalse(any(x.startswith("stop apt-daily") and x.endswith(".service") for x in ran),
                         "a run is waited for, not stopped")
        self.assertEqual(sum(x == "show -p ActiveState --value apt-daily-upgrade.service" for x in ran), 4,
                         "checked until it's done")
        self.assertIn("waiting for apt's own run to finish: apt-daily-upgrade.service", out)
        code, out, err, ran = self.run_hold_apt(jobs=2)
        self.assertEqual(code, 0, err)
        self.assertIn("waiting for apt's own run to finish: apt-daily.service", out, "a queued start counts")
        self.assertEqual(sum(x == "list-jobs --no-legend" for x in ran), 2 * 2, "each service, until no job is left")
        code, out, err, ran = self.run_hold_apt()
        self.assertEqual(code, 0, err)
        self.assertNotIn("waiting", out, "nothing running: no wait")

    def test_hold_apt_fails_on_a_run_that_never_ends(self):
        """A run still going after 15 minutes fails the step, rather than tests running beside it."""
        code, out, err, ran = self.run_hold_apt(busy={"apt-daily.service": "forever"})
        self.assertEqual(code, 1)
        self.assertIn("apt's own run still going after 15 minutes: apt-daily.service", err)
        self.assertEqual(sum(x == "show -p ActiveState --value apt-daily.service" for x in ran), 900 // 5 + 1)

    def test_debsecan_summary_parses_or_refuses(self):
        out = ("CVE-2026-0001 libfoo (fixed, high urgency)\n"
               "CVE-2026-0002 libbar (remotely exploitable, fixed, high urgency)\n"
               "TEMP-0000000-ABCDEF libbaz\n\n")
        self.assertEqual(pk.parse_debsecan(out), {"fixable": 3, "high": 2, "remote": 1})
        self.assertEqual(pk.parse_debsecan(""), {"fixable": 0, "high": 0, "remote": 0}, "nothing fixable")
        for bad in ("Error: suite trixie unknown\n", "CVE-2026-0001\n", "CVE-2026-0001 libfoo\n<html>\n",
                    "1 vulnerabilities\n"):
            with self.assertRaisesRegex(ValueError, "not a debsecan summary line"):
                pk.parse_debsecan(bad)

    def test_ubuntu_oval_summary_parses_or_refuses(self):
        """parse_oval: the distinct CVEs of the true notices a free update fixes, high and critical ones, network
        ones, and the further CVEs only Ubuntu Pro fixes; anything that isn't the extract's summary is refused."""
        out = ("oval 2026-12-09T23:11:00 noble 1901 4\n"
               "usn USN-8891-1 free CVE-2026-96889:medium:L\n"
               "usn USN-6673-3 free CVE-2024-26130:high:N,CVE-2026-96889:medium:L\n"   # a CVE in two notices: once
               "usn USN-6784-1 pro CVE-2024-31755:critical:N,CVE-2024-26130:high:N\n"   # already fixable: not pro
               "usn USN-6663-3 free -\n"
               "end 4\n")
        self.assertEqual(pk.parse_oval("oval x noble 1901 1\nusn - pro CVE-2026-9:-:-\nend 1\n"),
                         {"fixable": 0, "high": 0, "remote": 0, "pro": 1}, "a CVE with no priority; a Livepatch notice")
        self.assertEqual(pk.parse_oval(out), {"fixable": 2, "high": 1, "remote": 1, "pro": 1})
        self.assertEqual(pk.parse_oval("oval 2026-12-09T23:11:00 noble 1901 0\nend 0\n"),
                         {"fixable": 0, "high": 0, "remote": 0, "pro": 0}, "nothing missing")
        for bad, why in (("", "no OVAL summary"),
                         ("Evaluation done.\n", "no OVAL summary"),
                         ("oval 2026-12-09T23:11:00 noble 1901 0\n", "no OVAL summary"),
                         ("oval x noble 1901 0\nDefinition oval:com.ubuntu.noble:def:1: true\n", "not an OVAL summary"),
                         ("oval x noble 1901 1\nusn USN-1-1 free CVE-1:high:N\nend 1\n", "not an OVAL notice line"),
                         ("oval x noble 1901 1\nusn USN-1-1 maybe -\nend 1\n", "not an OVAL notice line"),
                         ("oval x noble 1901 2\nusn USN-1-1 free -\nend 2\n", "1 notice lines, but"),
                         ("oval x noble 1901 1\nusn USN-1-1 free -\nend 0\n", "1 notice lines, but"),
                         ("oval x noble 12 0\nend 0\n", "only 12 notices evaluated")):
            with self.assertRaisesRegex(ValueError, why, msg=bad):
                pk.parse_oval(bad)

    def oval_files(self, results, stamp=None, codename="noble", results_text=None, reworded=()):
        """A small OVAL file (three notices: a free fix, a Pro-only fix, one with both; "Free" and "Pro" in place of
        the phrases in <reworded>) and oscap results giving each <results>[i], in a temporary directory; returns the
        extract's (exit code, stdout, stderr)."""
        stamp = stamp or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        defs = ""
        for i, (usn, desc, cves) in enumerate((("USN-9001-1", "No subscription required", [("CVE-2026-1", "high",
                                                "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H")]),
                                               ("USN-9002-1", "Available with Ubuntu Pro: https://ubuntu.com/pro",
                                                [("CVE-2026-2", "critical", "")]),
                                               ("USN-9003-1", "No subscription required … Available with Ubuntu Pro",
                                                [("CVE-2026-3", "low", "CVSS:3.1/AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:N/A:N"),
                                                 ("CVE-2026-1", "high", "")]))):
            cve = "".join(f'<cve href="x" priority="{p}" cvss_vector="{v}">{c}</cve>' for c, p, v in cves)
            for phrase in reworded:
                desc = desc.replace(phrase, "Free" if phrase.startswith("No") else "Pro")
            defs += (f'<definition id="oval:com.ubuntu.noble:def:{i + 1}" class="patch" version="1"><metadata>'
                     f'<title>{usn} -- x</title><reference source="USN" ref_id="{usn}" ref_url="x"/>'
                     f'<description>{desc}</description><advisory><severity>High</severity>{cve}</advisory>'
                     '</metadata><criteria><criterion test_ref="oval:com.ubuntu.noble:tst:1" comment="x"/></criteria>'
                     '</definition>')
        oval = ('<oval_definitions xmlns="http://oval.mitre.org/XMLSchema/oval-definitions-5" '
                'xmlns:oval="http://oval.mitre.org/XMLSchema/oval-common-5" '
                'xmlns:linux-def="http://oval.mitre.org/XMLSchema/oval-definitions-5#linux">'
                f'<generator><oval:timestamp>{stamp}</oval:timestamp></generator>'
                '<definitions><definition id="oval:com.ubuntu.noble:def:100" class="inventory" version="1"><metadata>'
                f'<title>noble</title><description/></metadata></definition>{defs}</definitions>'
                '<tests><linux-def:dpkginfo_test id="oval:com.ubuntu.noble:tst:1" version="1" check="at least one" '
                'comment="x"/></tests></oval_definitions>')
        res = ('<oval_results xmlns="http://oval.mitre.org/XMLSchema/oval-results-5"><results><system><definitions>'
               + "".join(f'<definition definition_id="oval:com.ubuntu.noble:def:{i + 1}" result="{r}" version="1"/>'
                         for i, r in enumerate(results) if r is not None)
               + '</definitions></system></results></oval_results>')
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: [os.remove(os.path.join(d, f)) for f in os.listdir(d)] and os.rmdir(d))
        for name, text in (("oval.xml", oval), ("results.xml", results_text or res), ("extract.py", pk.OVAL_EXTRACT)):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(text)
        r = subprocess.run([sys.executable, "-I", os.path.join(d, "extract.py"), os.path.join(d, "oval.xml"),
                            os.path.join(d, "results.xml"), codename, "14"], capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def test_the_oval_extract_lists_the_true_notices_or_refuses(self):
        """OVAL_EXTRACT, as the test instance runs it: each true notice with its subscription and CVEs (priority and
        CVSS attack vector); exit 3 when it can't tell: a notice evaluated as error or unknown, or missing from the
        results, a stale file, a file for another release, or no notice saying "No subscription required"."""
        code, out, err = self.oval_files(("true", "true", "false"))
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertRegex(lines[0], r"^oval \S+ noble 3 2$")
        self.assertEqual(lines[1:], ["usn USN-9001-1 free CVE-2026-1:high:N",
                                     "usn USN-9002-1 pro CVE-2026-2:critical:-", "end 2"])
        self.assertEqual(pk.parse_oval(out.replace(" noble 3 2", " noble 300 2")),
                         {"fixable": 1, "high": 1, "remote": 1, "pro": 1}, "the parser reads the extract")
        code, out, _ = self.oval_files(("true", "true", "false"), reworded=("Available with Ubuntu Pro",))
        self.assertEqual((code, out.splitlines()[2]), (0, "usn USN-9002-1 free CVE-2026-2:critical:-"),
                         "the Pro phrase reworded alone isn't refused: a Pro-only notice counts as free, never fewer")
        code, out, _ = self.oval_files(("false", "false", "true"))
        self.assertEqual(out.splitlines()[1], "usn USN-9003-1 free CVE-2026-3:low:L,CVE-2026-1:high:-",
                         "a notice with a free fix and a Pro one is free")
        for results, kw, why in ((("true", "error", "false"), {}, "1 notice\\(s\\) evaluated as error"),
                                 (("true", "unknown", "false"), {}, "evaluated as unknown"),
                                 (("true", None, "false"), {}, "1 notice\\(s\\) not in oscap's results"),
                                 (("false",) * 3, {"stamp": "2026-01-01T00:00:00"}, "older than 14 days"),
                                 (("false",) * 3, {"stamp": "yesterday"}, "isn't a time"),
                                 (("false",) * 3, {"codename": "jammy"}, "isn't one of jammy's"),
                                 (("false",) * 3, {"results_text": "<oval_results"}, "can't read .*results.xml"),
                                 (("true",) * 3, {"reworded": ("No subscription required",)},
                                  "none of the 3 notices says 'No subscription required': can't tell free"),
                                 (("true",) * 3,
                                  {"reworded": ("No subscription required", "Available with Ubuntu Pro")},
                                  "none of the 3 notices says 'No subscription")):
            code, out, err = self.oval_files(results, **kw)
            self.assertEqual((code, out), (3, ""), why)
            self.assertRegex(err, why)

    def test_the_oval_scan_script(self):
        """The test instance's script: Canonical's file over HTTPS for the image's own codename (letters only),
        oscap's results, the extract run with python3 -I; valid bash."""
        s = pk.OVAL_SCAN
        self.assertIn("--proto '=https'", s)
        self.assertIn('"https://security-metadata.canonical.com/oval/com.ubuntu.$codename.usn.oval.xml.bz2"', s)
        self.assertIn("*[!a-z]*) echo \"not a release codename", s)
        self.assertIn('oscap oval eval --without-syschar --results "$d/results.xml" "$d/oval.xml" >/dev/null', s)
        self.assertIn(pk.OVAL_EXTRACT, s)
        self.assertIn(f'"$codename" {pk.OVAL_MAX_AGE_DAYS}\n', s)
        r = subprocess.run(["bash", "-n"], input=s, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_cve_text_never_shows_unknown_as_zero(self):
        zero = {"fixable": 0, "high": 0, "remote": 0, "scanner": "x"}
        self.assertEqual(pk.cve_text(zero), "0 CVEs with a fix (0 high)")
        self.assertEqual(pk.cve_text({"error": "e", "unknown": "no-scanner"}),
                         "CVEs unknown (no scanner for its parent)")
        self.assertEqual(pk.cve_text({"error": "e", "unknown": "unparsed"}),
                         "CVEs unknown (scanner output not understood)")
        for old in ({"error": "exit 1"}, {}, None):   # manifests from before `unknown`, or with no scan recorded
            self.assertEqual(pk.cve_text(old), "CVEs unknown (scan didn't run)", old)

    def test_pve_template_newest_amd64(self):
        sha = "c" * 128
        idx = ("Package: debian-13-standard\nVersion: 13.10-1\n"
               "Location: system/debian-13-standard_13.10-1_arm64.tar.zst\n\n"
               "Package: debian-13-standard\nVersion: 13.6-1\n"
               "Location: system/debian-13-standard_13.6-1_amd64.tar.zst\n"
               f"sha512sum: {sha}\n\n"
               "Package: debian-13-standard\nVersion: 13.10-1\n"
               "Location: system/debian-13-standard_13.10-1_amd64.tar.zst\n"
               f"sha512sum: {sha}\n\n"
               "Package: debian-12-standard\nVersion: 12.12-1\n"
               "Location: system/debian-12-standard_12.12-1_amd64.tar.zst\n")
        got = pk.parse_pve_template(idx, "debian-13-standard")
        self.assertEqual(got["version"], "13.10-1", "13.10 sorts after 13.6")
        self.assertEqual(got["file"], "debian-13-standard_13.10-1_amd64.tar.zst")

    def test_pve_template_from_the_nodes_signed_index(self):
        """The container parent comes from the node's own index (GET /nodes/<node>/aplinfo, which pveam update
        fetched and checked the signature of), never a download of the index over plain HTTP."""
        sha = "d" * 128
        rows = [{"package": "debian-13-standard", "version": "13.6-1", "sha512sum": sha,
                 "template": "debian-13-standard_13.6-1_amd64.tar.zst",
                 "location": "system/debian-13-standard_13.6-1_amd64.tar.zst"},
                {"package": "debian-13-standard", "version": "13.10-1",
                 "template": "debian-13-standard_13.10-1_amd64.tar.zst"}]   # no sha512: refused, not skipped
        with self.assertRaisesRegex(ValueError, "13.10-1: the template index has no sha512"):
            pk.parse_pve_template(rows, "debian-13-standard")
        calls = []
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), \
                mock.patch.object(pk, "pvesh_json", lambda *a: calls.append(a) or rows[:1]), \
                mock.patch.object(pk, "fetch", side_effect=AssertionError("no download")):
            got = pk.resolve("debian-13-standard")
        self.assertEqual(got, {"version": "13.6-1", "file": "debian-13-standard_13.6-1_amd64.tar.zst", "sha512": sha})
        self.assertEqual(calls, [("get", f"/nodes/{pk.here()}/aplinfo")])

    def test_the_ubuntu_template_from_the_same_index(self):
        """Proxmox's Ubuntu 24.04 template: its package's newest amd64 build in the node's index (the stanza as
        aplinfo-pve-9.dat lists it, checked 2026-12-11), never another release's."""
        sha = "5" * 128
        rows = [{"package": "ubuntu-24.04-standard", "version": "24.04-2", "sha512sum": sha,
                 "location": "system/ubuntu-24.04-standard_24.04-2_amd64.tar.zst"},
                {"package": "ubuntu-26.04-standard", "version": "26.04-1", "sha512sum": "6" * 128,
                 "location": "system/ubuntu-26.04-standard_26.04-1_amd64.tar.zst"},
                {"package": "debian-13-standard", "version": "13.6-1", "sha512sum": "d" * 128,
                 "location": "system/debian-13-standard_13.6-1_amd64.tar.zst"}]
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "pvesh_json", lambda *a: rows):
            got = pk.resolve("ubuntu-24.04-standard")
        self.assertEqual(got, {"version": "24.04-2", "file": "ubuntu-24.04-standard_24.04-2_amd64.tar.zst",
                               "sha512": sha})
        p = pk.BUILTIN["ubuntu-24.04-standard"]
        self.assertEqual((p.kind, p.distro, p.security, p.scanner, p.snapd),
                         ("lxc", "ubuntu", "ubuntu-security", "ubuntu-oval", False))
        self.assertEqual(pk.no_updates(p.name, {}), pk.NO_UPDATES + pk.NO_UPDATES_UBUNTU, "no snapd to purge")

    def test_a_containers_network_skip_is_its_distributions(self):
        """Proxmox writes a Debian container's network to /etc/network/interfaces and an Ubuntu one's to
        systemd-networkd's eth0.network: each baseline skips its own, never the other's; a VM skips neither."""
        deb = pk.baseline_skip({"parent": "debian-13-standard"}, False)
        ubu = pk.baseline_skip({"parent": "ubuntu-24.04-standard", "baselineSkip": ["/etc/x/y"]}, False)
        self.assertEqual(deb, pk.BASELINE_SKIP + ("/etc/network/interfaces", "/etc/timezone", "/etc/resolv.conf",
                                                  "/etc/ssh/sshd_config.d/" + pk.HOST_KEY_DROPIN),
                         "Debian's unchanged, in the same order")
        for p in pk.BUILTIN.values():   # a later parent's distribution needs its entries, or its build fails late
            self.assertIn(p.distro, pk.NO_UPDATES_DISTRO, p.name)
            if p.kind == "lxc":
                self.assertIn(p.distro, pk.BASELINE_SKIP_LXC_NET, p.name)
        self.assertEqual(ubu, pk.BASELINE_SKIP + ("/etc/systemd/network/eth0.network",) + pk.BASELINE_SKIP_LXC
                         + ("/etc/x/y",))
        self.assertNotIn("/etc/network/interfaces", ubu)
        self.assertNotIn("/etc/systemd/network/eth0.network", deb)
        self.assertFalse(pk.match_skip("/etc/systemd/network/10-mine.network", ubu), "a component's own is audited")
        self.assertEqual(pk.baseline_skip({"parent": "ubuntu-24.04-server-cloudimg"}, True), pk.BASELINE_SKIP)

    def test_every_family_named_has_a_whole_profile(self):
        """Every package family a parent, a security index or a CVE scanner names has a profile (FAMILIES), and each
        profile has every field: scripts non-empty, the callables callable. deb's is what the build ran before."""
        named = ({p.family for p in pk.BUILTIN.values()} | {s.family for s in pk.SECURITY.values()}
                 | {s.family for s in pk.SCANNERS.values()})
        for f in sorted(named):
            self.assertIn(f, pk.FAMILIES, f"{f}: a family with no profile")
        for name, fam in pk.FAMILIES.items():
            self.assertEqual(fam.name, name)
            for field in dataclasses.fields(pk.Family):
                v = getattr(fam, field.name)
                with self.subTest(family=name, field=field.name):
                    self.assertTrue(callable(v) if field.name in ("cmp", "parse_index", "seen")
                                    else isinstance(v, str) and v.strip())
        deb = pk.FAMILIES["deb"]
        self.assertEqual((deb.upgrade, deb.seal, deb.seal_lxc, deb.package_list, deb.owned_check, deb.no_updates,
                          deb.test_hold), (pk.UPGRADE, pk.SEAL, pk.SEAL_LXC, pk.PACKAGE_LIST, pk.OWNED_CHECK,
                                           pk.NO_UPDATES, pk.TEST_HOLD_APT))
        self.assertEqual(deb.upgrade_what, "apt full-upgrade")
        self.assertEqual(deb.cmp("1.0-1", "1.0-2"), -1)
        for p in pk.BUILTIN:
            self.assertIs(pk.family_of(p), pk.FAMILIES[pk.BUILTIN[p].family], p)

    def test_an_unknown_distribution_adds_nothing(self):
        """A parent whose distribution has no entry in NO_UPDATES_DISTRO or BASELINE_SKIP_LXC_NET gets its family's
        no-updates step and the container skips alone, never a KeyError."""
        ct = pk.BUILTIN["debian-13-standard"]
        with mock.patch.dict(pk.BUILTIN, {ct.name: dataclasses.replace(ct, distro="nosuch")}):
            self.assertEqual(pk.no_updates(ct.name, {}), pk.FAMILIES[ct.family].no_updates)
            self.assertEqual(pk.baseline_skip({"parent": ct.name}, False), pk.BASELINE_SKIP + pk.BASELINE_SKIP_LXC)

    def test_resolved_versions_are_debian_version_characters_only(self):
        self.assertEqual(pk.safe_version("2.1.292-1"), "2.1.292-1")
        for bad in ("1.0; rm -rf /", "$(id)", "1.0\n2", "", "-1.0", "~1", ":1", "a1.0", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                pk.safe_version(bad)

    def test_each_task_poll_fits_inside_the_time_left(self):
        seen = []

        def pv(*a, timeout=120):
            seen.append((a[0], timeout))
            upid = "UPID:node1:00001:00002:00003:download:f.qcow2:root@pam:"
            return upid if a[0] == "create" else '{"status": "running"}'
        with mock.patch.object(pk, "pvesh", side_effect=pv), mock.patch.object(pk, "TASK_POLL", 0.5):
            with self.assertRaises(RuntimeError):
                pk.run_task("node1", ("create", "/nodes/node1/storage/x/download-url"), 3)
        polls = [t for verb, t in seen if verb == "get"]   # not pvesh's own 120 s each: what's left (at least 1 s)
        self.assertGreater(len(polls), 2, seen)
        self.assertTrue(all(1 <= t <= 3 for t in polls) and polls[-1] < polls[0], seen)

    def test_the_proxmox_template_version_is_checked_too(self):
        rows = [{"package": "debian-13-standard", "version": "--help", "sha512sum": "e" * 128,
                 "location": "system/debian-13-standard_13.1-2_amd64.tar.zst"}]
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), mock.patch.object(pk, "pvesh_json", return_value=rows):
            with self.assertRaises(ValueError):
                pk.resolve("debian-13-standard")

    @staticmethod
    def runner_release(tag="v2.338.2", digest="sha256:" + "ab" * 32, body=None, name=None, **extra):
        """The parts of GitHub's release JSON the source reads (api.github.com/repos/actions/runner/releases/latest)."""
        v = tag[1:] if isinstance(tag, str) else ""
        assets = [{"name": f"actions-runner-osx-x64-{v}.tar.gz", "digest": "sha256:" + "00" * 32},
                  {"name": name or f"actions-runner-linux-x64-{v}.tar.gz", "digest": digest},
                  {"name": f"actions-runner-linux-arm64-{v}.tar.gz", "digest": "sha256:" + "11" * 32}]
        return json.dumps({"tag_name": tag, "draft": False, "assets": assets, "body": body, **extra})

    def test_github_runner_is_the_latest_releases_tag_and_linux_x64_digest(self):
        """[v]<x.y.z> only, and the linux-x64 tarball's asset digest (sha256:<64 hex>) as the hash, both put into the
        build's steps; no digest, or the release notes' linux-x64 SHA disagreeing, raises."""
        sha = "ab" * 32
        self.assertEqual(pk.parse_github_release(self.runner_release(), RUNNER_ASSET, "linux-x64"), {"version": "2.338.2", "sha256": sha})
        notes = ("- actions-runner-linux-x64-2.338.2.tar.gz "
                 f"<!-- BEGIN SHA linux-x64 -->{sha}<!-- END SHA linux-x64 -->"
                 f"\n- actions-runner-linux-arm64-2.338.2.tar.gz <!-- BEGIN SHA linux-arm64 -->{'11' * 32}"
                 "<!-- END SHA linux-arm64 -->")
        self.assertEqual(pk.parse_github_release(self.runner_release(body=notes), RUNNER_ASSET, "linux-x64")["sha256"], sha, "the notes agree")
        for other in (notes.replace(f"-->{sha}<", "--> <"), notes.replace(f"-->{sha}<", f"-->sha256:{sha}<"),
                      notes.replace(f"-->{sha}<", f"-->{sha[:-1]}<"), notes.replace(f"-->{sha}<", f"-->{sha}0<")):
            with self.subTest(notes=other):   # another shape of the notes' line: not compared, never a failure
                self.assertEqual(pk.parse_github_release(self.runner_release(body=other), RUNNER_ASSET, "linux-x64")["sha256"], sha)
        for bad in (self.runner_release(tag="v2.338"), '{"tag_name": "v2.338.2; reboot"}', '{}', '{"tag_name": 2}',
                    self.runner_release(tag="v2.338.2; reboot"),
                    self.runner_release(tag="v\u0662.338.2"),   # a digit, but not ASCII
                    self.runner_release(digest=None),
                    self.runner_release(digest=sha), self.runner_release(digest="sha512:" + "ab" * 64),
                    self.runner_release(digest="sha256:" + "AB" * 32), self.runner_release(digest=f"sha256:{sha}'; x"),
                    self.runner_release(name="actions-runner-linux-x64-2.338.1.tar.gz"),
                    self.runner_release(body=notes.replace(f"-->{sha}<", f"-->{'cd' * 32}<")),
                    json.dumps({"tag_name": "v2.338.2", "assets": None})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pk.parse_github_release(bad, RUNNER_ASSET, "linux-x64")
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), \
                mock.patch.object(pk, "fetch", return_value=self.runner_release("v9.9.9")) as f:
            self.assertEqual(pk.resolve("github-runner"), {"version": "9.9.9", "sha256": sha})
        f.assert_called_once_with("https://api.github.com/repos/actions/runner/releases/latest")

    def test_a_github_release_source_is_its_config(self):
        """repo, asset ({version} filled in) and notes_sha come from the source's config; with no notes_sha the notes
        aren't compared; a tag without the v is a version too."""
        src = {"type": "github-release", "repo": "example-org/tool", "asset": "tool-{version}-amd64.deb",
               "notes_sha": None}
        sha = "cd" * 32
        rel = json.dumps({"tag_name": "1.2.3", "assets": [{"name": "tool-1.2.3-amd64.deb", "digest": f"sha256:{sha}"}],
                          "body": f"<!-- BEGIN SHA linux-x64 -->{'ef' * 32}<!-- END SHA linux-x64 -->"})
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), mock.patch.object(pk, "SOURCES", {"tool": src}), \
                mock.patch.object(pk, "fetch", return_value=rel) as f:
            self.assertEqual(pk.resolve("tool"), {"version": "1.2.3", "sha256": sha})
        f.assert_called_once_with("https://api.github.com/repos/example-org/tool/releases/latest")
        with self.assertRaises(ValueError):
            pk.parse_github_release(rel, "tool-{version}-amd64.deb", "linux-x64")   # with the marker: compared
        with self.assertRaises(ValueError):
            pk.parse_github_release(rel, "tool-{version}-arm64.deb")   # no such asset

    def test_apt_source_highest_version_not_last_listed(self):
        packages = ("Package: example-tool\nVersion: 2.1.292-1\n\nPackage: example-tool\nVersion: 2.1.99-1\n\n"
                    "Package: other\nVersion: 9.9.9\n")
        self.assertEqual(pk.parse_apt_version(packages, "example-tool"), "2.1.292-1")
        with self.assertRaises(ValueError):
            pk.parse_apt_version(packages, "missing")
        src = {"type": "apt", "index": "https://apt.example.org/dists/stable/main/binary-amd64/Packages",
               "package": "example-tool"}
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), mock.patch.object(pk, "SOURCES", {"tool": src}), \
                mock.patch.object(pk, "fetch", return_value=packages) as f:
            self.assertEqual(pk.resolve("tool"), {"version": "2.1.292-1"})
        f.assert_called_once_with(src["index"])
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), mock.patch.object(pk, "SOURCES", {"tool": src}), \
                mock.patch.object(pk, "fetch", return_value="Package: example-tool\nVersion: 2.1;reboot\n"), \
                self.assertRaises(ValueError):
            pk.resolve("tool")   # a version a Debian version can't be: it would go into the steps

    def test_an_undeclared_source_is_refused(self):
        with mock.patch.object(pk, "SOURCES_FIXTURE", ""), mock.patch.object(pk, "SOURCES", {}), \
                self.assertRaises(ValueError) as cm:
            pk.resolve("github-runner")
        self.assertIn("not a parent, nor in pvebakery.yaml's sources", str(cm.exception))


class Plan(unittest.TestCase):
    def setUp(self):
        self.tree = bakery.build_tree()   # hello only, enabled

    def one(self, state, sources=SOURCES, now=NOW):
        (name, decision, reasons), = pk.plan(self.tree, state, sources, now)
        return decision, "; ".join(reasons)

    def built(self, **kw):
        return {"hello": {"recipe": "hello/1.0.0", "sources": {"debian-13-genericcloud": "20261015-2632"},
                          "built": "2026-10-15T03:00", **kw}}

    def test_never_built(self):
        self.assertEqual(self.one({}), ("build", "never built"))

    def test_up_to_date(self):
        self.assertEqual(self.one(self.built()), ("up to date", "recipe hello/1.0.0, built 2026-10-14T17:00Z"))

    def test_new_parent_image(self):
        d, r = self.one(self.built(sources={"debian-13-genericcloud": "20261001-2618"}))
        self.assertEqual((d, r), ("build", "debian-13-genericcloud 20261001-2618 → 20261015-2632"))

    def test_expression_match_only_ignores_dependency_updates(self):
        self.tree["pipelines"]["hello"]["schedule"] = {**self.tree["pipelines"]["hello"]["schedule"],
                                                       "startCondition": "expression-match-only"}
        d, _ = self.one(self.built(sources={"debian-13-genericcloud": "20261001-2618"}))
        self.assertEqual(d, "up to date")

    def test_recipe_version_changed(self):
        d, r = self.one(self.built(recipe="hello/0.9.0"))
        self.assertEqual((d, r), ("build", "recipe hello/0.9.0 → hello/1.0.0"))

    def test_monthly(self):
        d, r = self.one(self.built(built="2026-09-16T03:00"))
        self.assertEqual((d, r), ("build", "last build 30 days ago (max 30)"))

    def test_unreachable_source_waits(self):
        d, r = self.one({}, sources={"debian-13-genericcloud": {"error": "URLError: timed out"}})
        self.assertEqual(d, "waiting")
        self.assertIn("debian-13-genericcloud unreachable: URLError: timed out", r)

    def test_a_newer_proxmox_template_makes_hello_ct_due(self):
        self.tree["pipelines"] = {"hello-ct": dict(bakery.tree()["pipelines"]["hello-ct"], enabled=True)}
        rv = self.tree["pipelines"]["hello-ct"]["recipe"]
        state = {"hello-ct": {"recipe": rv, "sources": {"debian-13-standard": "13.6-1"}, "built": "2026-10-15T03:00"}}
        self.assertEqual(self.one(state), ("up to date", f"recipe {rv}, built 2026-10-14T17:00Z"))   # 03:00 local
        d, r = self.one(state, sources={**SOURCES, "debian-13-standard": {"version": "13.7-1"}})
        self.assertEqual((d, r), ("build", "debian-13-standard 13.6-1 → 13.7-1"))

    def test_a_new_runner_release_makes_github_actions_runner_due(self):
        self.tree["pipelines"] = {"github-actions-runner": bakery.tree()["pipelines"]["github-actions-runner"]}
        rv = self.tree["pipelines"]["github-actions-runner"]["recipe"]
        state = {"github-actions-runner": {"recipe": rv, "built": "2026-10-15T03:00", "sources": {
            "debian-13-genericcloud": "20261015-2632", "github-runner": SOURCES["github-runner"]["version"]}}}
        self.assertEqual(self.one(state)[0], "up to date")
        d, r = self.one(state, sources={**SOURCES, "github-runner": {"version": "2.331.0", "sha256": "f" * 64}})
        self.assertEqual((d, r), ("build", f"github-runner {SOURCES['github-runner']['version']} → 2.331.0"))

    def test_disabled_still_says_what_it_would_do(self):
        self.tree["pipelines"]["hello"]["enabled"] = False
        self.assertEqual(self.one({})[0], "disabled (would: build)")

    # A setup failure that isn't recorded (no room, the parent) backs off 6 h, then is due again
    def test_a_setup_failure_backs_off_six_hours(self):
        state = {"hello": {"backoff": {"at": "2026-10-16T09:00", "stage": "setup free space"}}}
        d, r = self.one(state, now=datetime.datetime(2026, 10, 16, 14, 59))
        self.assertEqual(d, "backing off")
        # shown in UTC: 09:00 and 15:00 local
        self.assertIn("setup failed at 2026-10-15T23:00Z (setup free space); due again from 2026-10-16T05:00Z", r)
        self.assertIn("never built", r, "the reasons it's due follow")
        self.assertEqual(self.one(state, now=datetime.datetime(2026, 10, 16, 15, 0))[0], "build")

    def test_a_back_off_never_holds_a_pipeline_with_nothing_to_do(self):
        state = self.built()
        state["hello"]["backoff"] = {"at": "2026-10-16T11:00", "stage": "setup parent"}
        self.assertEqual(self.one(state)[0], "up to date")


class Cli(bakery.TreeCase):
    """bin/pvebakery as a process, with the example site config and the fixture tree (--root)."""

    def run_cli(self, *argv, root=bakery.TREE):
        env = {**os.environ, "PVEBAKERY_CONFIG": EXAMPLE_CONFIG}
        p = subprocess.run([sys.executable, "-I", bakery.BIN, "--root", root, *argv], capture_output=True, text=True,
                           env=env, timeout=120)
        self.err = p.stderr
        return p.returncode, p.stdout

    def json_file(self, data, raw=None):
        f = tempfile.NamedTemporaryFile("wb" if raw is not None else "w", suffix=".json", delete=False)
        self.addCleanup(os.remove, f.name)
        with f:
            if raw is not None:
                f.write(raw)
            else:
                json.dump(data, f)
        return f.name

    def test_dry_run_offline(self):
        rc, out = self.run_cli("run", "--dry-run", "--state", "/nonexistent", "--sources-file", self.json_file(SOURCES),
                               "--now", "2026-10-16T12:00", "hello")
        self.assertEqual(rc, 0, self.err)
        self.assertIn("source debian-13-genericcloud: 20261015-2632", out)
        self.assertIn("pipeline hello: build: never built", out)
        self.assertIn("dry run: nothing built", out)
        # Covers hello only (the pipeline asked for): only the sources its recipe uses
        self.assertNotIn("github-runner", out, "only sources the pipelines use")
        self.assertNotIn("pipeline hello-ct", out)

    def test_run_without_dry_run_refuses(self):
        self.assertEqual(self.run_cli("run")[0], 2, self.err)

    def test_unknown_pipeline(self):
        self.assertEqual(self.run_cli("run", "--dry-run", "nope")[0], 1)
        self.assertIn("no pipeline nope", self.err)

    def test_malformed_value_is_an_error_not_a_crash(self):
        self.edit("pipelines/hello.yml", lambda d: d.update(infrastructure=["default"]))
        self.assertEqual(self.run_cli("check", root=self.root)[0], 1)
        self.assertIn("pvebakery: pipelines/hello.yml: malformed file: TypeError", self.err)
        self.assertNotIn("Traceback", self.err)

    def test_bad_state_is_an_error_not_a_traceback(self):
        src = self.json_file(SOURCES)
        for rec in ({"recipe": "hello/1.0.0", "sources": {}, "built": "yesterday"},
                    {"recipe": "hello/1.0.0", "sources": {}, "built": "2026-10-15T03:00+10:00"},   # UTC or none
                    {"recipe": "hello/1.0.0", "built": "2026-10-15T03:00"},
                    {"backoff": {"at": "2026-10-15T03:00", "stage": "setup parent"}}):   # only in backoff.json
            rc, _ = self.run_cli("run", "--dry-run", "--state", self.json_file({"hello": rec}), "--sources-file", src)
            self.assertEqual(rc, 1, rec)
            self.assertNotIn("Traceback", self.err, rec)
        for raw in (b'{"hello": {"recipe"', b"\xff\xfe not utf-8"):
            st = self.json_file(None, raw)
            self.assertEqual(self.run_cli("run", "--dry-run", "--state", st)[0], 1, raw)
            self.assertIn(f"{st}: can't read it: ", self.err, raw)

    def test_check(self):
        rc, out = self.run_cli("check")
        self.assertEqual(rc, 0, self.err)
        # the counts are the tree's: one component per <name>/<version>.yml, one recipe per version
        components = len(glob.glob(os.path.join(bakery.TREE, "components", "*", "*.yml")))
        recipes = len(glob.glob(os.path.join(bakery.TREE, "recipes", "*", "*.yml")))
        self.assertTrue(out.startswith(f"ok: {components} components, {recipes} recipes, "), out)
