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
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import NOW, SOURCES, pk

EXAMPLE_CONFIG = os.path.join(bakery.REPO, "examples", "pvebakery.yaml")
RUNNER_ASSET = "actions-runner-linux-x64-{version}.tar.gz"   # the github-runner source's asset


SIGNED = os.path.join(bakery.REPO, "tests", "fixtures", "signed-sums")


def signed_fixture(name):
    with open(os.path.join(SIGNED, name), "rb") as f:
        return f.read()


class SignedSums(unittest.TestCase):
    """A cloud parent's checksum file is used only once sqv has checked its signature by the pinned key: the real
    published files as fixtures (Ubuntu's release-20261213 SHA256SUMS and AlmaLinux 10's CHECKSUM, fetched
    2026-12-16; Ubuntu 26.04's release-20261212 SHA256SUMS and Rocky Linux 10's CHECKSUM, fetched 2026-12-17; each
    signature dearmored, as the site-data scan takes an armor line for key material), real sqv (/usr/bin/sqv,
    Debian's package sqv: run.sh refuses to run without it)."""
    UBUNTU = ("ubuntu-24.04-server-cloudimg", "ubuntu-release-20261213-SHA256SUMS")
    UBUNTU26 = ("ubuntu-26.04-server-cloudimg", "ubuntu-resolute-release-20261212-SHA256SUMS")
    ALMA = ("almalinux-10-genericcloud", "almalinux-10-CHECKSUM")
    ROCKY = ("rocky-10-genericcloud", "rocky-10-CHECKSUM")

    def test_every_signed_parents_keyring_is_its_pinned_key_alone(self):
        signed = {p.name for p in pk.BUILTIN.values() if p.signature}
        self.assertEqual(signed, {"ubuntu-24.04-server-cloudimg", "ubuntu-26.04-server-cloudimg",
                                  "almalinux-10-genericcloud", "rocky-10-genericcloud", "alpine-3.25-cloudinit"})
        self.assertFalse(pk.BUILTIN["debian-13-genericcloud"].signature, "Debian signs no SHA512SUMS")
        for name in signed:
            p = pk.BUILTIN[name]
            self.assertRegex(p.signer, r"^[0-9A-F]{40}$", name)
            with open(os.path.join(pk.KEYS, p.keyring), "rb") as f:
                self.assertEqual(pk.module("pgpkey").fingerprint(f.read()), p.signer, name)
        for p in pk.BUILTIN.values():
            if p.source != "cloud-index":
                self.assertFalse(p.signature or p.signer or p.keyring, p.name)

    def test_the_published_signatures_verify(self):
        for parent, sums in (self.UBUNTU, self.UBUNTU26, self.ALMA, self.ROCKY):
            pk.verify_signed(pk.BUILTIN[parent], signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_an_armored_signature_verifies_too(self):
        """Both upstreams publish theirs ASCII-armored; the armor is built here, never stored."""
        import base64
        p, (_, sums) = pk.BUILTIN[self.ALMA[0]], self.ALMA
        b64 = base64.encodebytes(signed_fixture(sums + ".sig")).decode()
        crc = base64.b64encode(pk.module("pgpkey").crc24(signed_fixture(sums + ".sig")).to_bytes(3, "big")).decode()
        dash = "-" * 5
        armored = f"{dash}BEGIN PGP SIGNATURE{dash}\n\n{b64}={crc}\n{dash}END PGP SIGNATURE{dash}\n"
        pk.verify_signed(p, signed_fixture(sums), armored.encode())

    def test_a_changed_checksum_file_doesnt_verify(self):
        for parent, sums in (self.UBUNTU, self.ALMA, self.ROCKY):
            data = signed_fixture(sums)
            bad = data.replace(data[:1], b"0" if data[:1] != b"0" else b"1", 1)
            with self.assertRaisesRegex(pk.Unverified, "doesn't verify"):
                pk.verify_signed(pk.BUILTIN[parent], bad, signed_fixture(sums + ".sig"))

    def test_another_keys_signature_doesnt_verify(self):
        """Ubuntu's SHA256SUMS against AlmaLinux's key (pinned and keyring both AlmaLinux's): sqv refuses it."""
        alma = pk.BUILTIN[self.ALMA[0]]
        wrong = dataclasses.replace(pk.BUILTIN[self.UBUNTU[0]], signer=alma.signer, keyring=alma.keyring)
        _, sums = self.UBUNTU
        with self.assertRaisesRegex(pk.Unverified, "doesn't verify"):
            pk.verify_signed(wrong, signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_rockys_signature_isnt_almalinuxs(self):
        """Rocky Linux's CHECKSUM against AlmaLinux's key: refused, as two EL10 rebuilds' keys must never stand in for
        each other."""
        alma = pk.BUILTIN[self.ALMA[0]]
        wrong = dataclasses.replace(pk.BUILTIN[self.ROCKY[0]], signer=alma.signer, keyring=alma.keyring)
        _, sums = self.ROCKY
        with self.assertRaisesRegex(pk.Unverified, "doesn't verify"):
            pk.verify_signed(wrong, signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_rockys_published_checksum_gives_its_images_digest(self):
        """The verified file parses: its BSD-style line for the Base image, not the LVM variant's or the alias's."""
        _, sums = self.ROCKY
        text = signed_fixture(sums).decode()
        self.assertEqual(pk.parse_sums(text, "Rocky-10-GenericCloud-Base-10.3-20261112.0.x86_64.qcow2", "sha256"),
                         "68eae06d402c8b19e7dca06e85bdc43a3476089afa3ee20d93d0d43cf9871e9e")
        self.assertEqual(pk.parse_sums(text, "Rocky-10-GenericCloud-LVM-10.3-20261112.0.x86_64.qcow2", "sha256"),
                         "6a0f68c4b86d7bb6767fc8ad91701a85e985531cdfd39892da2b3d5914f76b3e")

    def test_a_keyring_that_isnt_the_pinned_key_is_refused_before_sqv(self):
        p = dataclasses.replace(pk.BUILTIN[self.UBUNTU[0]], keyring=pk.BUILTIN[self.ALMA[0]].keyring)
        _, sums = self.UBUNTU
        with mock.patch.object(pk, "SQV", "/nonexistent/sqv"), \
                self.assertRaisesRegex(pk.Unverified, "holds EE6DB7B9.*not the pinned D2EB4462"):
            pk.verify_signed(p, signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_a_keyring_over_the_key_size_limit_is_refused(self):
        _, sums = self.UBUNTU
        with mock.patch.object(pk.module("pgpkey"), "MAX", 64), mock.patch.object(pk, "SQV", "/nonexistent/sqv"), \
                self.assertRaisesRegex(pk.Unverified, "more than 1 MiB"):
            pk.verify_signed(pk.BUILTIN[self.UBUNTU[0]], signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_sqv_must_name_the_pinned_key_not_only_exit_0(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "sqv")
            with open(fake, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\necho " + "AB" * 20 + "\n")
            os.chmod(fake, 0o755)
            _, sums = self.UBUNTU
            with mock.patch.object(pk, "SQV", fake), self.assertRaisesRegex(pk.Unverified, "names .* as the signer"):
                pk.verify_signed(pk.BUILTIN[self.UBUNTU[0]], signed_fixture(sums), signed_fixture(sums + ".sig"))

    def ubuntu_pages(self, sig):
        p = pk.BUILTIN[self.UBUNTU[0]]
        d = f"{p.index}release-20261213/"
        return p, {p.index: b'<a href="release-20261017/">x</a><a href="release-20261213/">x</a>',
                   f"{d}SHA256SUMS": signed_fixture(self.UBUNTU[1]), **({f"{d}SHA256SUMS.gpg": sig} if sig else {})}

    def resolve(self, pages, parent=None, code=404):
        """resolve <parent> (Ubuntu 24.04's cloud image by default) on <pages> (url: bytes; a missing one a <code>).
        fetch (text) is only for the index: the checksum file and its signature must come through fetch_raw, the bytes
        verified being the bytes parsed."""
        import urllib.error

        def raw(u):
            if u not in pages:
                raise urllib.error.HTTPError(u, code, "No", {}, None)
            return pages[u]

        def text(u):
            if u.endswith(("SHA256SUMS", "SHA256SUMS.gpg")):
                raise AssertionError(f"{u}: fetched as text, not the verified bytes")
            return raw(u).decode()
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), \
                mock.patch.object(pk, "fetch", text), mock.patch.object(pk, "fetch_raw", raw):
            return pk.resolve(parent or self.UBUNTU[0])

    def test_resolve_takes_the_digest_from_the_verified_file(self):
        p, pages = self.ubuntu_pages(signed_fixture(self.UBUNTU[1] + ".sig"))
        got = self.resolve(pages)
        self.assertEqual(got["version"], "20261213")
        self.assertEqual(got["sha256"], "ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2")

    def test_resolve_ubuntu_26_04_from_its_own_release_folders(self):
        """Ubuntu 26.04's cloud image: resolute's release folders (never noble's), its own file name in the verified
        SHA256SUMS, the same pinned key."""
        p = pk.BUILTIN[self.UBUNTU26[0]]
        d = f"{p.index}release-20261212/"
        pages = {p.index: b'<a href="release-20261129/">x</a><a href="release-20261212/">x</a><a href="release/">x</a>',
                 f"{d}SHA256SUMS": signed_fixture(self.UBUNTU26[1]),
                 f"{d}SHA256SUMS.gpg": signed_fixture(self.UBUNTU26[1] + ".sig")}
        got = self.resolve(pages, p.name)
        self.assertEqual(got["version"], "20261212")
        self.assertEqual(got["sha256"], "3deac6366b7ab3a2f0c60e96292362ec707ea245c8a5d3cbdff02f5afaa6f1c0")
        self.assertEqual(got["file"], "ubuntu-26.04-server-cloudimg-amd64-20261212.qcow2")
        self.assertEqual(got["url"], f"{d}ubuntu-26.04-server-cloudimg-amd64.img")
        self.assertIs(pk.parent_of_file(got["file"]), p)
        self.assertEqual((p.kind, p.distro, p.security, p.scanner, p.snapd),
                         ("vm", "ubuntu", "ubuntu-resolute-security", "ubuntu-oval", True))
        self.assertTrue(all("/dists/resolute-security/" in u for u in pk.SECURITY[p.security].urls))

    def test_no_sqv_fails_the_parent(self):
        """sqv missing (or hung): the checksum file isn't used, the parent fails as unverified."""
        _, sums = self.UBUNTU
        with mock.patch.object(pk, "SQV", "/nonexistent/sqv"), self.assertRaisesRegex(pk.Unverified, "sqv didn't run"):
            pk.verify_signed(pk.BUILTIN[self.UBUNTU[0]], signed_fixture(sums), signed_fixture(sums + ".sig"))

    def test_resolve_fails_the_parent_without_a_good_signature(self):
        """No signature file (404), or one over another file: resolve raises Unverified (a ValueError, so the cache
        keeps what it has and no build takes the digest), which the daily run warns about at once."""
        _, pages = self.ubuntu_pages(None)
        self.assertTrue(issubclass(pk.Unverified, ValueError))
        with self.assertRaisesRegex(pk.Unverified, "no SHA256SUMS.gpg beside SHA256SUMS"):
            self.resolve(pages)
        _, pages = self.ubuntu_pages(signed_fixture(self.ALMA[1] + ".sig"))
        with self.assertRaisesRegex(pk.Unverified, "doesn't verify"):
            self.resolve(pages)

    def test_a_signature_refused_beside_its_checksum_file_is_no_outage(self):
        """Any client error but the ones that mean "later" (408, 425, 429): the checksum file was served, so an error
        for its signature alone would hold the parent back with no warning for days. A server error is an outage."""
        import urllib.error
        _, pages = self.ubuntu_pages(None)
        for code in (400, 401, 403, 410):
            with self.subTest(code=code), \
                    self.assertRaisesRegex(pk.Unverified, rf"no SHA256SUMS.gpg beside SHA256SUMS \(HTTP {code}\)"):
                self.resolve(pages, code=code)
        for code in (408, 425, 429, 500, 503):
            with self.subTest(code=code), self.assertRaises(urllib.error.HTTPError):
                self.resolve(pages, code=code)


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

    def test_bsd_style_sums(self):
        """BSD's `<ALGO> (<file>) = <digest>` (sha256sum --tag; Rocky Linux's CHECKSUM, `# <file>: <n> bytes` comments
        between): only <algo>'s line for exactly that file, its digest the right length; GNU lines still read."""
        f = "Rocky-10-GenericCloud-Base-10.3-20261112.0.x86_64.qcow2"
        sums = (f"# {f}.CHECKSUM: 12 bytes\nSHA256 ({f}.CHECKSUM) = {'a' * 64}\n# {f}: 568000512 bytes\n"
                f"SHA512 ({f}) = {'c' * 128}\nSHA256 ({f}) = {'b' * 64}\n{'d' * 64}  other.qcow2\n")
        self.assertEqual(pk.parse_sums(sums, f, "sha256"), "b" * 64)
        self.assertEqual(pk.parse_sums(sums, f, "sha512"), "c" * 128)
        self.assertEqual(pk.parse_sums(sums, "other.qcow2", "sha256"), "d" * 64, "a GNU line beside them")
        for bad in (f"SHA256 ({f}) = {'b' * 63}\n", f"SHA256 ({f}) = {'B' * 64}\n", f"MD5 ({f}) = {'b' * 64}\n",
                    f"SHA256 (x{f}) = {'b' * 64}\n", f"SHA256 ({f}.x) = {'b' * 64}\n", f"# SHA256 ({f}) = {'b' * 64}\n",
                    f"sha256 ({f}) = {'b' * 64}\n"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "no sha256"):
                pk.parse_sums(bad, f, "sha256")

    def test_ubuntu_cloud_parent_from_its_descriptor(self):
        """Ubuntu's: release-<build> folders (a .N point release the newer, never release/), the same .img in each,
        SHA256SUMS with sha256sum's binary-mode *; cached as a .qcow2 named for its build."""
        p = pk.BUILTIN["ubuntu-24.04-server-cloudimg"]
        img = "ubuntu-24.04-server-cloudimg-amd64.img"
        pages = {p.index: '<a href="release-20260926/">x</a><a href="release-20261017/">x</a>'
                          '<a href="release-20261017.1/">x</a><a href="release/">x</a><a href="20261101/">x</a>',
                 f"{p.index}release-20261017.1/SHA256SUMS": f"{'c' * 64} *{img[:-4]}.manifest\n{'b' * 64} *{img}\n",
                 f"{p.index}release-20261017.1/SHA256SUMS.gpg": "sig"}
        checked = []
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__), \
                mock.patch.object(pk, "fetch_raw", lambda u: pages[u].encode()), \
                mock.patch.object(pk, "verify_signed", lambda *a: checked.append(a)):   # SignedSums checks it
            got = pk.resolve("ubuntu-24.04-server-cloudimg")
        self.assertEqual(checked, [(p, pages[f"{p.index}release-20261017.1/SHA256SUMS"].encode(), b"sig")])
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
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__), \
                mock.patch.object(pk, "verify_signed", side_effect=AssertionError("Debian signs no SHA512SUMS")):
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
                                      "ubuntu-24.04-server-cloudimg": "vm", "ubuntu-24.04-standard": "lxc",
                                      "ubuntu-26.04-server-cloudimg": "vm", "ubuntu-26.04-standard": "lxc",
                                      "almalinux-10-genericcloud": "vm", "almalinux-10-standard": "lxc",
                                      "rocky-10-genericcloud": "vm", "rocky-10-standard": "lxc",
                                      "alpine-3.25-cloudinit": "vm", "alpine-3.24-standard": "lxc"})
        self.assertEqual(pk.parent_of_file("debian-13-genericcloud-amd64-20261015-2632.qcow2").name,
                         "debian-13-genericcloud")
        self.assertEqual(pk.parent_of_file("debian-13-standard_13.10-1_amd64.tar.zst").name, "debian-13-standard")
        for f in ("ubuntu-24.04-standard_24.04-2_amd64.tar.zst", "ubuntu-24.04-standard_24.04-3.1_amd64.tar.zst"):
            self.assertEqual(pk.parent_of_file(f).name, "ubuntu-24.04-standard", f)
        for f in ("ubuntu-26.04-standard_26.04-1_amd64.tar.zst", "ubuntu-26.04-standard_26.04-2.1_amd64.tar.zst"):
            self.assertEqual(pk.parent_of_file(f).name, "ubuntu-26.04-standard", f)
        for name in ("debian-13-standard_13.10-1_arm64.tar.zst", "debian-13-genericcloud-amd64-latest.qcow2",
                     "ubuntu-24.04-standard_26.04-1_amd64.tar.zst", "ubuntu-26.04-standard_24.04-1_amd64.tar.zst",
                     "ubuntu-26.10-standard_26.10-1_amd64.tar.zst", "ubuntu-26.04-standard_26.04-1_arm64.tar.zst",
                     "img-hello-1.0.0-1.qcow2", "someone-elses.qcow2"):
            self.assertIsNone(pk.parent_of_file(name), name)
        for p in pk.BUILTIN.values():
            self.assertIn(p.checksum, pk.CHECKSUMS, p.name)
            if p.source == "pve-template":
                self.assertEqual(p.checksum, "sha512", f"{p.name}: pveam's index records only a sha512")
            self.assertIn(p.family, pk.FAMILIES, p.name)
            self.assertEqual(pk.SECURITY[p.security].family, p.family, f"{p.name}: its security index's family")
        for s in pk.SECURITY.values():
            self.assertTrue(s.name.endswith("-security") and s.urls, s.name)
            for url in s.urls:   # deb: an apt Packages file; rpm: a repository's repomd.xml; apk: a secdb file
                self.assertRegex(url, {"deb": r"^https://[^/]+/.+/Packages\.xz$",
                                       "rpm": r"^https://[^/]+/.+/repodata/repomd\.xml$",
                                       "apk": pk.SECDB_URL.pattern}[s.family], s.name)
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

        def fetch_raw(url):
            opened.append(url)
            return bodies[url]
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch_raw", fetch_raw):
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

    def test_dnfs_timers_are_each_disabled_and_masked(self):
        """An AlmaLinux parent's step (NO_UPDATES_DNF): dnf-makecache's and dnf-automatic's timers each disabled and
        masked, a missing one (dnf-automatic, not in the cloud image) masked too so a later install stays off, no wants
        link left, their services and PackageKit's offline update masked; nothing asked of apt."""
        timers = tuple(pk.DNF_TIMERS.split())
        ran, left = self.run_timers(pk.no_updates("almalinux-10-genericcloud", {}), timers, timers[1:])
        for t in timers:
            self.assertIn(f"mask {t}", ran)
            self.assertEqual(f"disable {t}" in ran, t == "dnf-makecache.timer", t)
        for s in ("dnf-makecache.service", "dnf-automatic.service", "packagekit-offline-update.service"):
            self.assertIn(f"mask {s}", ran)
        self.assertEqual(left, [])

    def test_rpm_vm_seal_removes_rpmdb_shm(self):
        """SEAL_DNF removes rpm's SQLite -shm (RPMDB_SHM), left by the build's own reads of the database
        (https://github.com/sethkor/pvebakery/issues/189), after the last command that opens it (dnf clean all), so
        the image holds none; the path is the skip-shm rule's. A container's seal leaves it."""
        line = f"rm -f {pk.RPMDB_SHM}\n"
        self.assertIn(line, pk.SEAL_DNF)
        self.assertLess(pk.SEAL_DNF.index("dnf clean all"), pk.SEAL_DNF.index(line))
        for recipe in ({}, {"agentPermissive": False}, {"keepKdump": True, "keepCockpit": True}):
            seal = pk.vm_seal(pk.SEAL_DNF, recipe)
            after = seal[seal.index(line) + len(line):]
            self.assertIsNone(re.search(r"\b(rpm|dnf)\b", after), f"nothing after it opens the database: {recipe}")
        self.assertEqual(pk.BASELINE_SKIP_SHM_VM_DISTRO["almalinux"], (pk.RPMDB_SHM,))
        self.assertNotIn("sqlite-shm", pk.SEAL_LXC_DNF)

    def test_rpm_vm_seal_keeps_an_open_databases_shm(self):
        """RPMDB_SHM_RM under bash, /proc and the file in a temporary directory: removed when no process has the
        database open, kept with a line for the build log when one does (removing it then isn't safe)."""
        db = "/usr/lib/sysimage/rpm/rpmdb.sqlite"
        for target, kept in ((db, True), (f"{db}-wal", True), ("/var/log/messages", False), (f"/srv{db}", False)):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as d:
                os.makedirs(f"{d}/proc/42/fd")
                os.symlink(target, f"{d}/proc/42/fd/3")
                shm = f"{d}/shm"
                with open(shm, "w", encoding="utf-8"):
                    pass
                script = pk.RPMDB_SHM_RM.replace("/proc/", f"{d}/proc/").replace(f"rm -f {pk.RPMDB_SHM}",
                                                                                f"rm -f {shm}")
                r = subprocess.run(["bash", "-c", "set -eu\n" + script], capture_output=True, text=True, timeout=30,
                                   check=True)
                self.assertEqual(os.path.exists(shm), kept)
                self.assertEqual("still open" in r.stdout, kept)
        self.assertIn(pk.RPMDB_SHM_RM, pk.SEAL_DNF)

    def test_rpm_vm_seal_masks_kdump(self):
        """SEAL_DNF masks kdump.service (MASK_KDUMP), so a guest's first boot doesn't write kdump's initramfs under
        /boot (https://github.com/sethkor/pvebakery/issues/168): disabled and masked, its wants link gone, and a
        parent without kdump (disable fails) still masks it without failing the seal. A container's seal leaves it."""
        self.assertIn(pk.MASK_KDUMP, pk.SEAL_DNF)
        self.assertLess(pk.SEAL_DNF.index(pk.MASK_KDUMP), pk.SEAL_DNF.index(pk.RESTORECON), "the link gets its label")
        self.assertNotIn("kdump", pk.SEAL_LXC_DNF)
        self.assertNotIn("kdump", pk.SEAL)
        for missing in ((), ("kdump.service",)):
            with self.subTest(missing=missing):
                script = pk.MASK_KDUMP.replace(pk.CRASHKERNEL_FILES, "/nonexistent/cmdline")   # the host's own aside
                ran, left = self.run_timers("set -eu\n" + script, ("kdump.service",), missing)
                self.assertIn("mask kdump.service", ran)
                self.assertEqual("disable kdump.service" in ran, not missing)
                self.assertEqual(left, [])

    def crashkernel(self, entries, grubby_removes=True):
        """MASK_KDUMP's crashkernel= removal under bash, with its files (CRASHKERNEL_FILES) in a temporary directory
        holding <entries> ({name: content}: a boot entry `entries/<x>.conf`, `grub`, `cmdline`) and a fake grubby that
        drops crashkernel=<value> from them, but not from GRUB_CMDLINE_LINUX_DEFAULT, as the real one (or, without
        <grubby_removes>, nothing). Returns (exit code, stdout, stderr, grubby's arguments or None, the files after)."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "entries"))
            for name, text in entries.items():
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(text)
            files = f"{d}/entries/*.conf {d}/grub {d}/cmdline"
            bindir = os.path.join(d, "fakebin")
            os.makedirs(bindir)
            fakes = {"systemctl": "#!/bin/sh\nexit 0\n",
                     "grubby": (f'#!/bin/sh\necho "$*" > {d}/grubby\n'
                                + (f"for f in {files}; do [ -f \"$f\" ] && "
                                   "sed -i -E '/^GRUB_CMDLINE_LINUX_DEFAULT=/!s/ ?crashkernel=[^ \"]*//' \"$f\"; "
                                   "done\n" if grubby_removes else "")
                                + "exit 0\n")}
            for name, body in fakes.items():
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write(body)
                os.chmod(os.path.join(bindir, name), 0o755)
            script = "set -eu\n" + pk.MASK_KDUMP.replace(pk.CRASHKERNEL_FILES, files) \
                .replace("/etc/systemd/system", os.path.join(d, "systemd")).replace("/etc/default/grub", f"{d}/grub")
            self.assertIn(files, script)
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
            called = None
            if os.path.exists(os.path.join(d, "grubby")):
                with open(os.path.join(d, "grubby"), encoding="utf-8") as f:
                    called = f.read().strip()
            after = {}
            for name in entries:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    after[name] = f.read()
            return r.returncode, r.stdout, r.stderr, called, after

    def test_rpm_vm_seal_removes_crashkernel(self):
        """With kdump masked, MASK_KDUMP removes crashkernel= from every kernel's entry and what a later kernel gets,
        through grubby (https://github.com/sethkor/pvebakery/issues/189); an image without it calls no grubby (which
        would write /etc/kernel/cmdline); one still there after grubby fails the seal."""
        entries = {"entries/a-6.12.0-55.el10.x86_64.conf":
                   "title AlmaLinux\noptions root=UUID=x ro console=ttyS0 crashkernel=2G-64G:256M,64G-:512M\n",
                   "grub": 'GRUB_CMDLINE_LINUX="console=ttyS0 crashkernel=2G-64G:256M,64G-:512M"\n'}
        code, out, err, called, after = self.crashkernel(entries)
        self.assertEqual(code, 0, err)
        self.assertEqual(called, "--update-kernel=ALL --remove-args=crashkernel")
        self.assertNotIn("crashkernel", "".join(after.values()))
        self.assertIn("crashkernel= removed from the kernel command line", out)
        self.assertIn("kdump.service masked", out)
        for before, want in (("console=ttyS0,115200n8 no_timer_check crashkernel=1G-4G:192M,64G-:512M",
                              "console=ttyS0,115200n8 no_timer_check"),
                             ("crashkernel=256M quiet", "quiet"), ("quiet crashkernel=1G:1M rhgb", "quiet rhgb"),
                             ("crashkernel=256M", "")):
            for q in "\"'":   # Rocky Linux 10's image has it in both lines, in double quotes
                with self.subTest(default=before, quote=q):
                    code, _, err, _, after = self.crashkernel(dict(entries, grub=(
                        f'{entries["grub"]}GRUB_CMDLINE_LINUX_DEFAULT={q}{before}{q}\nGRUB_TIMEOUT=0\n')))
                    self.assertEqual(code, 0, err)
                    self.assertEqual(after["grub"], 'GRUB_CMDLINE_LINUX="console=ttyS0"\n'
                                     f'GRUB_CMDLINE_LINUX_DEFAULT={q}{want}{q}\nGRUB_TIMEOUT=0\n')
        code, out, err, called, after = self.crashkernel({"entries/a.conf": "options root=UUID=x ro\n"})
        self.assertEqual((code, called), (0, None), err)
        self.assertNotIn("crashkernel= removed", out)
        code, out, err, called, after = self.crashkernel(entries, grubby_removes=False)
        self.assertEqual(code, 1)
        self.assertIn("crashkernel= still on the kernel command line", err)

    def test_keep_kdump_leaves_kdump_and_crashkernel(self):
        """vm_seal: keepKdump: true swaps the rpm VM seal's kdump mask and crashkernel= removal for a line saying
        they're kept, and nothing else; with keepCockpit too, both swaps; unset or false, the seal is as it is; deb's
        and apk's VM seals have no mask, so the flag changes nothing."""
        kept = pk.vm_seal(pk.SEAL_DNF, {"keepKdump": True})
        self.assertNotIn(pk.MASK_KDUMP, kept)
        self.assertNotIn("grubby", kept)
        self.assertIn(pk.KEEP_KDUMP, kept)
        self.assertEqual(kept.replace(pk.KEEP_KDUMP, pk.MASK_KDUMP), pk.SEAL_DNF, "only the mask changes")
        self.assertIn(pk.MASK_COCKPIT, kept, "cockpit is still masked")
        both = pk.vm_seal(pk.SEAL_DNF, {"keepKdump": True, "keepCockpit": True})
        self.assertEqual(both.replace(pk.KEEP_KDUMP, pk.MASK_KDUMP).replace(pk.KEEP_COCKPIT, pk.MASK_COCKPIT),
                         pk.SEAL_DNF)
        for recipe in ({}, {"keepKdump": False}):
            self.assertEqual(pk.vm_seal(pk.SEAL_DNF, recipe), pk.SEAL_DNF, recipe)
        for seal in (pk.SEAL, pk.SEAL_APK):
            self.assertEqual(pk.vm_seal(seal, {"keepKdump": True}), seal)

    def test_rpm_vm_seal_writes_cloud_inits_networkmanager_drop_in(self):
        """SEAL_DNF writes cloud-init's NetworkManager drop-in (NM_DROPIN_DNF) as cloud-init's renderer writes it at a
        guest's first boot, byte for byte, 0600, so the baseline holds it and an audit checks its content
        (https://github.com/sethkor/pvebakery/issues/189); a file or a link already there is left alone, and nothing is
        written where NetworkManager's conf.d isn't. Not in a container's seal."""
        cloud_init = ("# This is generated by cloud-init. Do not edit.\n#\n[.config]\n  enable=nm-version-min:1.40\n"
                      "[connection.30-cloud-init-ip6-addr-gen-mode]\n"
                      "  # Select EUI64 to be used if the profile does not specify it.\n  ipv6.addr-gen-mode=0\n\n")
        self.assertEqual(pk.NM_IP6_DROPIN_CONTENT, cloud_init, "cloud-init 24.4 to 26.2's NM_IPV6_ADDR_GEN_CONF")
        self.assertIn(pk.NM_DROPIN_DNF, pk.SEAL_DNF)
        self.assertLess(pk.SEAL_DNF.index(pk.NM_DROPIN_DNF), pk.SEAL_DNF.index(pk.RESTORECON), "it gets its label")
        self.assertNotIn("NetworkManager", pk.SEAL_LXC_DNF)
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "conf.d")
            f = os.path.join(conf, "30-cloud-init-ip6-addr-gen-mode.conf")
            script = "set -eu\n" + pk.NM_DROPIN_DNF.replace("/etc/NetworkManager/conf.d", conf) \
                .replace("chown 0:0", "true")
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(conf), "no conf.d: nothing written")
            os.makedirs(conf)
            for before in (None, "[main]\ndns=none\n"):
                with self.subTest(before=before):
                    if before is not None:
                        with open(f, "w", encoding="utf-8") as fh:
                            fh.write(before)
                    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    with open(f, "rb") as fh:
                        self.assertEqual(fh.read(), (before or cloud_init).encode())
                    if before is None:
                        self.assertEqual(os.stat(f).st_mode & 0o7777, 0o600)
            os.remove(f)
            os.symlink("/nonexistent", f)
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(os.path.islink(f), "a dangling link isn't written through")

    def test_rpm_vm_seal_masks_cockpit(self):
        """SEAL_DNF masks cockpit.socket (MASK_COCKPIT), so an EL VM guest doesn't listen on 9090/tcp
        (https://github.com/sethkor/pvebakery/issues/186): disabled and masked, its wants link gone, and a parent
        without cockpit (AlmaLinux's, perhaps: disable fails) still masks it without failing the seal. Not in a
        container's seal, nor in deb's or apk's VM seal."""
        self.assertIn(pk.MASK_COCKPIT, pk.SEAL_DNF)
        self.assertLess(pk.SEAL_DNF.index(pk.MASK_COCKPIT), pk.SEAL_DNF.index(pk.RESTORECON), "the link gets its label")
        for other in (pk.SEAL_LXC_DNF, pk.SEAL, pk.SEAL_LXC, pk.SEAL_APK, pk.SEAL_LXC_APK):
            self.assertNotIn("cockpit", other)
        for missing in ((), ("cockpit.socket",)):
            with self.subTest(missing=missing):
                ran, left = self.run_timers("set -eu\n" + pk.MASK_COCKPIT, ("cockpit.socket",), missing)
                self.assertIn("mask cockpit.socket", ran)
                self.assertEqual("disable cockpit.socket" in ran, not missing)
                self.assertEqual(left, [])

    def test_keep_cockpit_leaves_the_socket(self):
        """vm_seal: keepCockpit: true swaps the rpm VM seal's mask for a line saying it's kept, and nothing else;
        unset or false, the seal is as it is; deb's and apk's VM seals have no mask, so the flag changes nothing."""
        kept = pk.vm_seal(pk.SEAL_DNF, {"keepCockpit": True})
        self.assertNotIn(pk.MASK_COCKPIT, kept)
        self.assertNotIn("systemctl mask cockpit", kept)
        self.assertIn(pk.KEEP_COCKPIT, kept)
        self.assertEqual(kept.replace(pk.KEEP_COCKPIT, pk.MASK_COCKPIT), pk.SEAL_DNF, "only the mask changes")
        self.assertIn(pk.MASK_KDUMP, kept, "kdump is still masked")
        for recipe in ({}, {"keepCockpit": False}):
            self.assertEqual(pk.vm_seal(pk.SEAL_DNF, recipe), pk.SEAL_DNF, recipe)
        for seal in (pk.SEAL, pk.SEAL_APK):
            self.assertEqual(pk.vm_seal(seal, {"keepCockpit": True}), seal)

    def test_rpm_vm_seal_writes_cloud_inits_default_locale(self):
        """SEAL_DNF writes /etc/locale.conf (LOCALE_DNF) as cloud-init's rhel apply_locale rewrites an existing one with
        its default locale: `LANG=en_US.UTF-8` and a newline, no header, 0644, so a default first boot leaves the
        baseline's file as it is; a file the image already has, or a link, is left alone. Not in a container's seal."""
        self.assertIn(pk.LOCALE_DNF, pk.SEAL_DNF)
        self.assertLess(pk.SEAL_DNF.index(pk.LOCALE_DNF), pk.SEAL_DNF.index(pk.RESTORECON), "the file gets its label")
        self.assertNotIn("locale.conf", pk.SEAL_LXC_DNF)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "locale.conf")
            script = "set -eu\n" + pk.LOCALE_DNF.replace("/etc/locale.conf", f).replace("chown 0:0", "true")
            for before in (None, "LANG=de_DE.UTF-8\n"):
                with self.subTest(before=before):
                    if before is not None:
                        with open(f, "w", encoding="utf-8") as fh:
                            fh.write(before)
                    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    with open(f, "rb") as fh:
                        self.assertEqual(fh.read(), (before or "LANG=en_US.UTF-8\n").encode())
                    if before is None:
                        self.assertEqual(os.stat(f).st_mode & 0o7777, 0o644)
            os.remove(f)
            os.symlink("/nonexistent", f)
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(os.path.islink(f), "a dangling link isn't written through")

    def test_hold_dnf_stops_the_timers_and_waits_for_a_run(self):
        """TEST_HOLD_DNF, as TEST_HOLD_APT: dnf's timers stopped and masked first, a dnf-makecache run waited for."""
        timers = pk.DNF_TIMERS.split()
        code, out, err, ran = self.run_hold_apt(busy={"dnf-makecache.service": 2}, script=pk.TEST_HOLD_DNF)
        self.assertEqual(code, 0, err)
        self.assertEqual(ran[:2 * len(timers)], [x for t in timers for x in (f"stop {t}", f"mask {t}")])
        self.assertIn("waiting for dnf's own run to finish: dnf-makecache.service", out)
        self.assertIn("dnf's timers stopped and masked in the test instance", out)
        code, out, err, _ = self.run_hold_apt(unmaskable=(timers[0],), script=pk.TEST_HOLD_DNF)
        self.assertEqual(code, 0, err)
        self.assertIn(f"couldn't mask {timers[0]} (a unit file of its own in /etc?): stopped only", err,
                      "as apt's: a timer stopped but not masked is said on stderr, and doesn't stop the step")
        code, out, err, _ = self.run_hold_apt(busy={"dnf-automatic-install.service": "forever"},
                                              script=pk.TEST_HOLD_DNF)
        self.assertEqual(code, 1)
        self.assertIn("dnf's own run still going after 15 minutes: dnf-automatic-install.service", err)

    def test_rpm_version_order(self):
        """rpm_cmp as rpm orders EVRs (rpmvercmp's cases, rpm's own tests): the epoch first, runs of digits and of
        letters, separators all alike, leading zeros ignored, ~ before everything, ^ after the end; ValueError for an
        EVR rpm wouldn't take."""
        for a, b, want in (("1.0", "1.0", 0), ("1.0", "2.0", -1), ("2.0.1", "2.0", 1), ("2.0.1a", "2.0.1", 1),
                           ("5.5p10", "5.5p1", 1), ("5.5p1", "5.5p2", -1), ("10xyz", "10.1xyz", -1),
                           ("xyz10", "xyz10.1", -1), ("1.0", "1_0", 0), ("1.0aa", "1.0a", 1), ("1.01", "1.1", 0),
                           ("1.a", "1.0", -1), ("1.0~rc1", "1.0", -1), ("1.0~rc1", "1.0~rc2", -1),
                           ("1.0~rc1~git123", "1.0~rc1", -1), ("1.0^", "1.0", 1), ("1.0^git1", "1.0", 1),
                           ("1.0^git1", "1.01", -1), ("1.0^20160101", "1.0.1", -1), ("1.0~rc1^git1", "1.0", -1),
                           ("1.0~rc1^git1", "1.0~rc1", 1), ("1.0^git1~pre", "1.0^git1", -1)):
            with self.subTest(a=a, b=b):
                self.assertEqual(pk.rpmvercmp(a, b), want)
                self.assertEqual(pk.rpmvercmp(b, a), -want)
        for a, b, want in (("1:1.0-1", "2.0-1", 1), ("0:1.0-1", "1.0-1", 0), ("1.0-1", "1.0-2", -1),
                           ("3.5.1-4.el10_1", "3.5.1-4.el10_1.1", -1),
                           ("6.12.0-55.20.1.el10_0", "6.12.0-211.47.1.el10_2", -1),
                           ("1:3.5.10-1.el10_3.alma.1", "1:3.5.10-1.el10_3", 1)):
            self.assertEqual(pk.rpm_cmp(a, b), want, (a, b))
        for bad in ("1.0", "", "-1", "1.0-", "x:1.0-1", "1-2-3", "1.0-1 2", "1.0-1;x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pk.rpm_cmp(bad, "1.0-1")

    UPDATEINFO = ('<?xml version="1.0" encoding="UTF-8"?>\n<updates>'
                  '<update from="x" status="final" type="security" version="3"><id>ALSA-2026:1</id>'
                  '<pkglist><collection>'
                  '<package name="openssl-libs" version="3.5.1" release="4.el10_1" epoch="1" arch="x86_64"/>'
                  '<package name="openssl" version="3.5.1" release="4.el10_1" epoch="1" arch="src"/>'
                  '<package name="bash" version="5.2.26" release="6.el10" epoch="0" arch="x86_64"/>'
                  '</collection></pkglist></update>'
                  '<update from="x" status="final" type="security" version="3"><id>ALSA-2026:2</id>'
                  '<pkglist><collection>'
                  '<package name="bash" version="5.2.26" release="6.el10_1" epoch="0" arch="x86_64"/>'
                  '<package name="bash" version="5.2.26" release="5.el10" epoch="0" arch="x86_64"/>'
                  '<package name="tzdata" version="2026a" release="1.el10" arch="noarch"/>'
                  '<package name="odd" version="1-2" release="1" epoch="0" arch="x86_64"/>'
                  '</collection></pkglist></update>'
                  '<update from="x" status="final" type="bugfix" version="3"><id>ALBA-2026:3</id><pkglist><collection>'
                  '<package name="bash" version="9.9" release="1.el10" epoch="0" arch="x86_64"/>'
                  '</collection></pkglist></update></updates>')

    @staticmethod
    def repomd(href, sha):
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<repomd xmlns="http://linux.duke.edu/metadata/repo" '
                'xmlns:rpm="http://linux.duke.edu/metadata/rpm"><revision>1</revision>'
                '<data type="primary"><checksum type="sha256">' + "0" * 64 + '</checksum>'
                '<location href="repodata/x-primary.xml.gz"/></data>'
                f'<data type="updateinfo"><checksum type="sha256">{sha}</checksum>'
                f'<open-checksum type="sha256">{"1" * 64}</open-checksum><location href="{href}"/></data>'
                '</repomd>').encode()

    def test_updateinfo_security_advisories_newest_fix_each(self):
        """parse_updateinfo: every package of the security advisories (never a bugfix one, never a source package), its
        newest fixed EVR, the epoch only when it isn't 0; an EVR rpm wouldn't take is skipped, the rest kept."""
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            got = pk.parse_updateinfo(self.UPDATEINFO.encode(), "almalinux-security")
        self.assertEqual(got, {"openssl-libs": "1:3.5.1-4.el10_1", "bash": "5.2.26-6.el10_1",
                               "tzdata": "2026a-1.el10"})
        self.assertIn("odd '1-2-1' isn't an rpm version; skipped", err.getvalue())
        with self.assertRaisesRegex(ValueError, "updateinfo doesn't parse"):
            pk.parse_updateinfo(b"<updates", "x")

    def test_repomd_names_the_updateinfo_and_its_sha256(self):
        sha = "ab" * 32
        self.assertEqual(pk.repomd_updateinfo(self.repomd(f"repodata/{sha}-updateinfo.xml.gz", sha)),
                         (f"repodata/{sha}-updateinfo.xml.gz", sha))
        for href, s, why in (("../../evil.xml.gz", sha, "isn't a file in repodata/"),
                             ("https://elsewhere.example/u.xml.gz", sha, "isn't a file in repodata/"),
                             ("repodata/u.xml.zst", sha, "isn't a file in repodata/"),
                             ("repodata/u.xml.gz", "AB" * 32, "has no sha256"),
                             ("repodata/u.xml.gz", "ab", "has no sha256")):
            with self.subTest(href=href), self.assertRaisesRegex(ValueError, why):
                pk.repomd_updateinfo(self.repomd(href, s))
        with self.assertRaisesRegex(ValueError, "names no updateinfo"):
            pk.repomd_updateinfo(self.repomd("x", sha).replace(b'type="updateinfo"', b'type="other"'))
        with self.assertRaisesRegex(ValueError, "repomd.xml doesn't parse"):
            pk.repomd_updateinfo(b"<repomd")

    def test_the_almalinux_security_index_is_both_repositories_checked(self):
        """almalinux-security: BaseOS's and AppStream's repomd.xml, each updateinfo fetched beside it and checked
        against the sha256 it names (gzip or xz), read as one index; one that doesn't match fails the whole index,
        never "no fixes"."""
        import gzip
        import hashlib
        import lzma
        filler = "".join(f'<package name="pkg{i}" version="1.0" release="1.el10" epoch="0" arch="x86_64"/>'
                         for i in range(120))
        base = gzip.compress(self.UPDATEINFO.replace("</collection>", filler + "</collection>", 1).encode())
        app = lzma.compress(self.UPDATEINFO.replace('release="6.el10_1"', 'release="6.el10_2"')
                            .replace("</collection>", filler.replace("pkg", "app") + "</collection>", 1).encode())
        feed = pk.SECURITY["almalinux-security"]
        self.assertEqual([u.split("/")[-5] for u in feed.urls], ["BaseOS", "AppStream"])
        bodies = {}
        for url, blob, ext in ((feed.urls[0], base, "gz"), (feed.urls[1], app, "xz")):
            sha = hashlib.sha256(blob).hexdigest()
            href = f"repodata/{sha}-updateinfo.xml.{ext}"
            bodies[url] = self.repomd(href, sha)
            bodies[url.rsplit("/repodata/", 1)[0] + "/" + href] = blob
        opened = []

        def fetch_raw(url):
            opened.append(url)
            return bodies[url]
        err = io.StringIO()
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch_raw", fetch_raw), \
                mock.patch.object(sys, "stderr", err):
            index = pk.security_index("almalinux-security")
            self.assertEqual(len(opened), 4)
            self.assertEqual((index["bash"], index["openssl-libs"], len(index)),
                             ("5.2.26-6.el10_2", "1:3.5.1-4.el10_1", 243))
            bodies[opened[1]] = gzip.compress(b"<updates/>")   # BaseOS's updateinfo, not the file repomd.xml names
            with self.assertRaisesRegex(ValueError, "isn't the file repomd.xml names"):
                pk.security_index("almalinux-security")

    def test_rpm_fixes_match_the_newest_of_an_installonly_package(self):
        """The kernel installed at two versions (an upgrade keeps the old one): a fix is matched against the newest,
        the one the image boots, so the old one can't make the pipeline due on every run."""
        pkgs = ["kernel 6.12.0-55.20.1.el10_0", "kernel 6.12.0-211.47.1.el10_2", "bash 5.2.26-6.el10",
                "gpg-pubkey 2bd35a76-6655d9f8", "gpg-pubkey c2a1e572-668fe8ef"]
        index = {"kernel": "6.12.0-211.47.1.el10_2", "bash": "5.2.26-6.el10_1"}
        self.assertEqual(pk.security_fixes({"packages": pkgs}, index, family="rpm"),
                         [("bash", "5.2.26-6.el10", "5.2.26-6.el10_1")])
        index["kernel"] = "6.12.0-264.27.1.el10_3"
        self.assertIn(("kernel", "6.12.0-211.47.1.el10_2", "6.12.0-264.27.1.el10_3"),
                      pk.security_fixes({"packages": pkgs[::-1]}, index, family="rpm"), "in any order")
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):   # a line that doesn't parse never hides a valid one after it
            self.assertEqual(pk.security_fixes({"packages": ["bash x", "bash 5.2.26-6.el10"]}, index, family="rpm"),
                             [("bash", "5.2.26-6.el10", "5.2.26-6.el10_1")])

    def test_dnf_seen_asks_dnf_for_the_lacking_fixes_only(self):
        """dnf_seen: one `dnf repoquery` naming the packages whose fix the image lacks (never a name rpm couldn't
        have issued: counted as tried instead), its EVRs read with a 0 epoch dropped; a fix it doesn't offer is said;
        dnf failing is None (every fix still lacking counts as tried)."""
        lines = []
        log = pk.RunLog(lines.append)
        b = mock.Mock()
        b.exec.return_value = (0, "bash 0:5.2.26-6.el10\nbash 5.2.26-6.el10_1\nopenssl-libs 1:3.5.1-4.el10\n", "")
        pkgs = ["bash 5.2.26-6.el10", "openssl-libs 1:3.5.1-4.el10", "-x 1-1", "zsh 5.9-1.el10"]
        index = {"bash": "5.2.26-6.el10_1", "openssl-libs": "1:3.5.1-4.el10_1", "-x": "2-1", "zsh": "5.9-1.el10"}
        with mock.patch.object(pk, "stdout_cut", lambda inst: False):
            seen = pk.dnf_seen(b, pkgs, index, log)
            self.assertEqual(b.exec.call_args[0][0],
                             "set -e\ndnf -q repoquery --qf '%{name} %{evr}' bash openssl-libs\n")
            self.assertEqual(seen, {"-x": {"2-1"}, "bash": {"5.2.26-6.el10", "5.2.26-6.el10_1"},
                                    "openssl-libs": {"1:3.5.1-4.el10"}})
            self.assertTrue(any("dnf here doesn't offer openssl-libs 1:3.5.1-4.el10_1 yet" in x for x in lines), lines)
            self.assertEqual(pk.security_tried(pkgs, index, None, seen, "rpm"),
                             {"bash": "5.2.26-6.el10_1", "-x": "2-1"})
            b.exec.return_value = (1, "", "Error: Failed to download metadata")
            self.assertIsNone(pk.dnf_seen(b, pkgs, index, log))
            self.assertIsNone(pk.dnf_seen(b, pkgs, None, log), "no index: nothing asked")

    def test_the_user_data_restarts_the_agent_only_to_lift_an_el_allow_list(self):
        """EL_AGENT (bootcmd and runcmd), under bash with a fake systemctl, semodule and logger: with no
        /etc/sysconfig/qemu-ga (Debian, Ubuntu) or an empty FILTER_RPC_ARGS (a test instance, a guest), nothing is
        touched and the agent isn't restarted, so no exec running through it is cut; with EL's allow-list, the
        permissive module is loaded first, then the list is emptied and the agent's restart queued (--no-block: bootcmd
        must not wait on a unit). A failed load is reported and fails the script, leaving the list as it was so
        the runcmd copy or the next boot tries again; with no semodule, the list is still lifted. The agent is
        then started by AGENT_ON (systemd's enable --now, or OpenRC's rc-update and rc-service)."""
        self.assertIn(f'bootcmd:\n  - [sh, -c, "{pk.EL_AGENT}"]\n', pk.USER_DATA)
        self.assertIn(f'runcmd:\n  - [sh, -c, "{pk.EL_AGENT}"]\n  - [sh, -c, "{pk.AGENT_ON}"]\n', pk.USER_DATA)
        self.assertNotIn("restart", pk.USER_DATA.replace(pk.EL_AGENT, ""), "no other restart")
        self.assertNotIn('"', pk.EL_AGENT, "it sits in a YAML double-quoted string")
        with tempfile.TemporaryDirectory() as d:
            bindir = os.path.join(d, "fakebin")
            os.makedirs(bindir)
            log, conf = os.path.join(d, "fake.log"), os.path.join(d, "qemu-ga")
            cil = os.path.join(d, "permissive_qemu_ga.cil")
            for name, body in (("systemctl", 'echo "systemctl $*" >> "$FAKE_LOG"\n'),
                               ("logger", 'echo "logger $*" >> "$FAKE_LOG"\n'),
                               ("semodule", 'echo "semodule $* $(cat "$2") list=$(grep FILTER "$FAKE_CONF")"'
                                            ' >> "$FAKE_LOG"\nexit "${FAKE_SEMODULE_EXIT:-0}"\n')):
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(bindir, name), 0o755)
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log, FAKE_CONF=conf)
            el = pk.EL_AGENT.replace("/etc/sysconfig/qemu-ga", conf).replace("/run/permissive_qemu_ga.cil", cil)
            el = el.replace("\\\\n", "\\n")   # YAML's double-quoted string makes \\n printf's \n

            def run(text, script=el, semodule_exit=0):
                if os.path.exists(log):
                    os.remove(log)
                if text is not None:
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(text)
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                                   env=dict(env, FAKE_SEMODULE_EXIT=str(semodule_exit)))
                ran = ""
                if os.path.exists(log):
                    with open(log, encoding="utf-8") as f:
                        ran = f.read()
                if not os.path.exists(conf):
                    return r.returncode, ran, None
                with open(conf, encoding="utf-8") as f:
                    return r.returncode, ran, f.read()
            el_list = '# x\nFILTER_RPC_ARGS="--allow-rpcs=guest-ping,guest-info"\n'
            self.assertEqual(run(None), (0, "", None), "Debian, Ubuntu: nothing")
            loaded = f"semodule -i {cil} (typepermissive virt_qemu_ga_t) list={el_list[4:-1]}\n"
            lifted = '# x\n#pvebakery: FILTER_RPC_ARGS="--allow-rpcs=guest-ping,guest-info"\nFILTER_RPC_ARGS=\n'
            self.assertEqual(run(el_list), (0, loaded + "systemctl --no-block restart qemu-guest-agent\n", lifted),
                             "EL's list lifted once, after the module loaded, and the restart queued; the package's "
                             "list kept as a comment")
            self.assertEqual(run(lifted), (0, "", lifted), "lifted, the comment beside it: nothing")
            self.assertEqual(run("# x\nFILTER_RPC_ARGS=\n"), (0, "", "# x\nFILTER_RPC_ARGS=\n"),
                             "already lifted: nothing")
            code, ran, after = run(el_list, semodule_exit=1)
            self.assertNotEqual(code, 0, "a failed load fails the script")
            self.assertEqual(after, el_list, "the list is left, so the next run tries the module again")
            self.assertNotIn("systemctl", ran, "no restart")
            self.assertIn(f"logger -s -t pvebakery semodule -i {cil} failed", ran, "reported")
            self.assertEqual(run(el_list, script=el.replace("semodule", "no-such-semodule")),
                             (0, "systemctl --no-block restart qemu-guest-agent\n", lifted),
                             "no semodule (no SELinux tooling): the list is still lifted")
            # agentPermissive: false's seal step puts the package's file back as it was, byte for byte
            with open(conf, "w", encoding="utf-8") as f:
                f.write(el_list)
            self.assertEqual(run(None)[0], 0)
            with open(conf, encoding="utf-8") as f:
                self.assertEqual(f.read(), lifted)
            back = pk.AGENT_CONFINED.replace("/etc/sysconfig/qemu-ga", conf)
            self.assertEqual(run(None, script="set -eu\n" + back)[2], el_list, "EL_AGENT undone")
            # an upgrade changed the package's file: rpm left the new one as .rpmnew, whose list is the one put back
            newer = '# y\nFILTER_RPC_ARGS="--allow-rpcs=guest-ping,guest-info,guest-get-osinfo"\n'
            for rpmnew, want in ((newer, "# x\n" + newer.split("\n")[1] + "\n"), (el_list, el_list),
                                 ("# y\n#FILTER_RPC_ARGS=\n", el_list)):
                with self.subTest(rpmnew=rpmnew):
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(lifted)
                    with open(conf + ".rpmnew", "w", encoding="utf-8") as f:
                        f.write(rpmnew)
                    r = subprocess.run(["bash", "-c", "set -eu\n" + back.replace("semodule", "no-such-semodule")],
                                       capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    with open(conf, encoding="utf-8") as f:
                        self.assertEqual(f.read(), want)
                    self.assertEqual("from " + conf + ".rpmnew" in r.stdout, want != el_list, r.stdout)
            os.remove(conf + ".rpmnew")

    def test_agent_confined_removes_the_module_without_a_reload(self):
        """AGENT_CONFINED under bash with a fake semodule: the permissive module, where it's loaded, removed with -n (no
        reload: the seal and the baseline still run through the agent), and only then; no semodule, nothing; a file
        EL_AGENT never touched is left as it is. A failing `semodule -l`, or the module still listed after the
        removal, fails the seal rather than leaving the agent permissive unsaid."""
        with tempfile.TemporaryDirectory() as d:
            bindir = os.path.join(d, "fakebin")
            os.makedirs(bindir)
            log, conf = os.path.join(d, "fake.log"), os.path.join(d, "qemu-ga")
            with open(os.path.join(bindir, "semodule"), "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\nif [ "$1" = -l ]; then\n  [ -z "${FAKE_LIST_FAILS:-}" ] || exit 1\n'
                        '  [ -z "${FAKE_LIST_FAILS_AFTER:-}" ] || [ ! -e "$FAKE_LOG.removed" ] || exit 1\n'
                        '  for m in $FAKE_MODULES; do\n'
                        '    if [ "$m" = permissive_qemu_ga ] && [ -e "$FAKE_LOG.removed" ] &&\n'
                        '       [ -z "${FAKE_STUCK:-}" ]; then\n'
                        '      continue\n    fi\n    echo "$m"\n  done\n  exit 0\nfi\n'
                        'echo "semodule $*" >> "$FAKE_LOG"\ntouch "$FAKE_LOG.removed"\n')
            os.chmod(os.path.join(bindir, "semodule"), 0o755)
            script = "set -eu\n" + pk.AGENT_CONFINED.replace("/etc/sysconfig/qemu-ga", conf)
            untouched = 'FILTER_RPC_ARGS="--allow-rpcs=guest-ping"\n'
            for modules, want in (("selinux permissive_qemu_ga", "semodule -n -r permissive_qemu_ga\n"),
                                  ("selinux permissive_qemu_ga_x", "")):
                with self.subTest(modules=modules):
                    for stale in (log, log + ".removed"):
                        if os.path.exists(stale):
                            os.remove(stale)
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(untouched)
                    env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log,
                               FAKE_MODULES=modules)
                    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    ran = ""
                    if os.path.exists(log):
                        with open(log, encoding="utf-8") as f:
                            ran = f.read()
                    self.assertEqual(ran, want)
                    with open(conf, encoding="utf-8") as f:
                        self.assertEqual(f.read(), untouched, "no comment of EL_AGENT's: left as it is")
            r = subprocess.run(["bash", "-c", script.replace("semodule", "no-such-semodule")], capture_output=True,
                               text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            for emptied in ("FILTER_RPC_ARGS=\n", "# rewritten by a component\n"):
                with self.subTest(conf=emptied):
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(emptied)
                    env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log,
                               FAKE_MODULES="selinux")
                    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
                    self.assertNotEqual(r.returncode, 0, "no allow-list left: the seal fails")
                    self.assertIn("would accept guest-exec", r.stderr)
            with open(conf, "w", encoding="utf-8") as f:
                f.write(untouched)
            for extra in ({"FAKE_LIST_FAILS": "1"}, {"FAKE_STUCK": "1"}, {"FAKE_LIST_FAILS_AFTER": "1"}):
                with self.subTest(**extra):
                    for stale in (log, log + ".removed"):
                        if os.path.exists(stale):
                            os.remove(stale)
                    env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_LOG=log,
                               FAKE_MODULES="selinux permissive_qemu_ga", **extra)
                    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
                    self.assertNotEqual(r.returncode, 0, "the module may still be loaded: the seal fails")

    def test_agent_permissive_false_confines_the_agent_in_the_rpm_vm_seal(self):
        """vm_seal: agentPermissive: false adds AGENT_CONFINED to the rpm VM seal, before the labels are set back, and
        nothing else; true or unset, the seal is as it is; with keepCockpit too, both apply."""
        seal = pk.vm_seal(pk.SEAL_DNF, {"agentPermissive": False})
        self.assertIn(pk.AGENT_CONFINED, seal)
        self.assertLess(seal.index(pk.AGENT_CONFINED), seal.index(pk.RESTORECON))
        self.assertEqual(seal.replace(pk.AGENT_CONFINED, ""), pk.SEAL_DNF, "only that is added")
        for recipe in ({}, {"agentPermissive": True}):
            self.assertEqual(pk.vm_seal(pk.SEAL_DNF, recipe), pk.SEAL_DNF, recipe)
        both = pk.vm_seal(pk.SEAL_DNF, {"agentPermissive": False, "keepCockpit": True})
        self.assertIn(pk.AGENT_CONFINED, both)
        self.assertIn(pk.KEEP_COCKPIT, both)

    def test_the_rpm_package_list_and_owned_check_under_bash(self):
        """RPM_PACKAGE_LIST with a fake rpm: "name EVR" lines, sorted; rpm failing fails the step. OWNED_CHECK_RPM
        with a fake rpm -qa: a package owning the directory, or anything under it, is exit 5 with "<pkg>: <path>"
        (a path that only starts with the same letters isn't); rpm failing is 4, no rpm 3; unowned, it's made 0755, or
        set 0755 from 2755."""
        with tempfile.TemporaryDirectory() as d:
            bindir = os.path.join(d, "fakebin")
            os.makedirs(bindir)
            fake = os.path.join(bindir, "rpm")
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])

            def rpm(out, code=0):
                with open(fake, "w", encoding="utf-8") as f:
                    f.write(f"#!/bin/sh\nprintf '%s' '{out}'\nexit {code}\n")
                os.chmod(fake, 0o755)
            rpm("zsh 5.9-1.el10\nbash 5.2.26-6.el10\nopenssl-libs 1:3.5.1-4.el10\n")
            r = subprocess.run(["bash", "-c", pk.RPM_PACKAGE_LIST], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual((r.returncode, r.stdout),
                             (0, "bash 5.2.26-6.el10\nopenssl-libs 1:3.5.1-4.el10\nzsh 5.9-1.el10\n"), r.stderr)
            self.assertIn("%|EPOCH?{%{EPOCH}:}:{}|%{VERSION}-%{RELEASE}", pk.RPM_PACKAGE_LIST)
            rpm("", 1)
            r = subprocess.run(["bash", "-c", pk.RPM_PACKAGE_LIST], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(r.returncode, 1, "a failing rpm fails the step (pipefail)")

            cfg = os.path.join(d, "etc-app")

            def owned(out, code=0):
                rpm(out, code)
                script = pk.OWNED_CHECK_RPM.replace("@DIR@", cfg).replace("chown 0:0 ", "true ")
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
                return r.returncode, r.stdout
            files = f"bash: /usr/bin/bash\nfilesystem: /etc\nother: {cfg}-not\n"
            self.assertEqual(owned(files), (0, ""))
            self.assertEqual(os.stat(cfg).st_mode & 0o7777, 0o755)
            os.chmod(cfg, 0o2755)   # GNU chmod keeps a directory's setgid bit for 0755: what 00755 is for
            self.assertEqual(owned(files), (0, ""))
            self.assertEqual(os.stat(cfg).st_mode & 0o7777, 0o755, "a component's g+s cleared")
            os.rmdir(cfg)
            self.assertEqual(owned(files + f"tools: {cfg}/secrets/k\n"), (5, f"tools: {cfg}/secrets/k\n"))
            self.assertEqual(owned(files + f"tools: {cfg}\n"), (5, f"tools: {cfg}\n"))
            self.assertFalse(os.path.lexists(cfg), "owned: nothing made")
            self.assertEqual(owned("", 1)[0], 4, "rpm -qa failing: can't tell")
            script = pk.OWNED_CHECK_RPM.replace("@DIR@", cfg)
            r = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True, timeout=30,
                               env=dict(env, PATH=d))   # no rpm (nor anything else) on the PATH
            self.assertEqual(r.returncode, 3, r.stderr)

    def run_hold_apt(self, busy=None, jobs=0, missing=(), unmaskable=(), script=None):
        """TEST_HOLD_APT (or <script>) under bash with fakes: a systemctl whose `stop` of a unit in <missing> fails
        (`mask` of one succeeds, as real systemd's makes the /dev/null link for a unit that doesn't exist), whose
        `mask` of a unit in <unmaskable> fails (as a real one does when a unit file of its own sits in
        /etc/systemd/system), whose apt service <s> reads as activating for the next busy[s] checks ("forever":
        always), and whose list-jobs shows a queued apt-daily.service start for the next <jobs> calls; a sleep that
        returns at once. Returns (exit code, stdout, stderr, what systemctl was asked, one line per call)."""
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
            r = subprocess.run(["bash", "-c", script or pk.TEST_HOLD_APT], capture_output=True, text=True, timeout=30,
                               env=env)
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
        self.assertIn("couldn't mask apt-daily-upgrade.timer (a unit file of its own in /etc?): stopped only", err,
                      "a mask that fails is said on stderr, and doesn't stop the step")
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

    def test_the_almalinux_oval_extract_and_scan(self):
        """OVAL_EXTRACT for AlmaLinux's ALSA OVAL (its 6th argument almalinux): each true advisory free, its CVEs'
        impact read as a priority (Important as high) with the CVSS 3 attack vector; a definition that isn't an ALSA
        one is refused. parse_oval reads it; ALMA_OVAL_SCAN fetches the image's own major version's file over HTTPS."""
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        advisories = (("ALSA-2026:101", [("CVE-2026-11", "Important", "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"),
                                         ("CVE-2026-12", "Moderate", "CVSS:3.1/AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:N/A:N")]),
                      ("ALSA-2026:102", [("CVE-2026-13", "Critical", "")]),
                      ("ALSA-2026:103", [("CVE-2026-14", "Low", "CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:L/I:N/A:N")]))

        def extract(results, prefix="oval:org.almalinux.alsa:def:"):
            defs = "".join(
                f'<definition id="{prefix}{i + 1}" version="1" class="patch"><metadata><title>{a}: x (Important)'
                f'</title><reference ref_id="{a}" source="ALSA" ref_url="x"/><description>x</description>'
                '<advisory from="x"><severity>Important</severity>'
                + "".join(f'<cve public="20260101" href="x" impact="{imp}" cvss3="{v}">{c}</cve>' for c, imp, v in cves)
                + '</advisory></metadata><criteria operator="OR"><criterion test_ref="t" comment="x"/></criteria>'
                '</definition>' for i, (a, cves) in enumerate(advisories))
            oval = ('<oval_definitions xmlns="http://oval.mitre.org/XMLSchema/oval-definitions-5" '
                    'xmlns:oval="http://oval.mitre.org/XMLSchema/oval-common-5"><generator>'
                    f'<oval:timestamp>{stamp}</oval:timestamp></generator><definitions>{defs}</definitions>'
                    '</oval_definitions>')
            res = ('<oval_results xmlns="http://oval.mitre.org/XMLSchema/oval-results-5"><results><system><definitions>'
                   + "".join(f'<definition definition_id="{prefix}{i + 1}" result="{r}" version="1"/>'
                             for i, r in enumerate(results)) + '</definitions></system></results></oval_results>')
            with tempfile.TemporaryDirectory() as d:
                for name, text in (("oval.xml", oval), ("results.xml", res), ("extract.py", pk.OVAL_EXTRACT)):
                    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                        f.write(text)
                r = subprocess.run([sys.executable, "-I", os.path.join(d, "extract.py"), os.path.join(d, "oval.xml"),
                                    os.path.join(d, "results.xml"), "10", "14", "almalinux"], capture_output=True,
                                   text=True, timeout=60)
            return r.returncode, r.stdout, r.stderr
        code, out, err = extract(("true", "true", "false"))
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertRegex(lines[0], r"^oval \S+ 10 3 2$")
        self.assertEqual(lines[1:], ["alsa ALSA-2026:101 free CVE-2026-11:high:N,CVE-2026-12:medium:L",
                                     "alsa ALSA-2026:102 free CVE-2026-13:critical:-", "end 2"])
        self.assertEqual(pk.parse_oval(out.replace(" 10 3 2", " 10 932 2")),
                         {"fixable": 3, "high": 2, "remote": 1, "pro": 0})
        code, out, err = extract(("false",) * 3, prefix="oval:com.ubuntu.noble:def:")
        self.assertEqual((code, out), (3, ""))
        self.assertIn("isn't one of 10's", err)
        with self.assertRaisesRegex(ValueError, "not an OVAL notice line"):
            pk.parse_oval("oval x 10 932 1\nalsa ALSA-2026 free -\nend 1\n")
        s = pk.ALMA_OVAL_SCAN
        self.assertIn("--proto '=https'", s)
        self.assertIn('"https://security.almalinux.org/oval/org.almalinux.alsa-$major.xml.bz2"', s)
        self.assertIn("*[!0-9]*) echo \"not a release major version", s)
        self.assertIn(pk.OVAL_EXTRACT, s)
        self.assertIn(f'"$major" {pk.OVAL_MAX_AGE_DAYS} almalinux\n', s)
        self.assertIs(pk.CVE_SCANS["almalinux-oval"][1], pk.parse_oval)
        r = subprocess.run(["bash", "-n"], input=s, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    UPDATEINFO_OUT = ("updateinfo 812\n"
                      "RLSA-2026:301 Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                      "RHSA-2026:301 Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                      "CC-BY-4.0     Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                      "CVE-2026-11   Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                      "CVE-2026-11   Moderate/Sec.  openssl-1:3.5.1-4.el10_1.x86_64\n"
                      "CVE-2026-12   Moderate/Sec.  curl-8.12.1-2.el10_1.x86_64\n"
                      "CVE-2026-13   Critical/Sec.  kernel-6.12.0-124.8.1.el10_1.x86_64\n"
                      "CVE-2026-14   Unknown/Sec.   glibc-2.39-58.el10_1.x86_64\n"
                      "end\n")

    def test_updateinfo_scan_counts_or_refuses(self):
        """rocky-updateinfo's output: distinct CVEs, high those of any Important or Critical advisory, remote None
        (updateinfo has no CVSS vector: unknown, never 0); an advisory's own, vendor and licence references (dnf lists
        every reference but bugzilla's) are read, not counted. Anything else, or fewer advisory lines known than
        UPDATEINFO_MIN (dnf read no updateinfo), is refused, never counted as a clean image."""
        self.assertEqual(pk.parse_updateinfo_scan(self.UPDATEINFO_OUT), {"fixable": 4, "high": 2, "remote": None})
        self.assertEqual(pk.parse_updateinfo_scan("updateinfo 812\nend\n"), {"fixable": 0, "high": 0, "remote": None},
                         "nothing lacking: a real zero, the advisories having been read")
        for bad, why in (("", "no updateinfo summary"), ("end\n", "no updateinfo summary"),
                         ("updateinfo 812\nCVE-2026-1 Important/Sec. x-1-1.x86_64\n", "not an updateinfo summary"),
                         ("updateinfo 99\nend\n", "fewer than 100"),
                         ("updateinfo 812\nRLSA-2026:1 bugfix x-1-1.x86_64\nend\n", "not a dnf updateinfo line"),
                         ("updateinfo 812\nCVE-2026-1 Important/Sec.\nend\n", "not a dnf updateinfo line"),
                         ("updateinfo 812\nCVE-2026-1 bugfix x-1-1.x86_64\nend\n", "not a dnf updateinfo line"),
                         ("Error: Failed to download metadata\nend\n", "not an updateinfo summary")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, why):
                pk.parse_updateinfo_scan(bad)
        self.assertEqual(pk.CVE_SCANS["rocky-updateinfo"][:2], (pk.UPDATEINFO_SCAN, pk.parse_updateinfo_scan))
        self.assertTrue(pk.UPDATEINFO_SCAN.isascii(), "the guest agent takes only ASCII")
        self.assertEqual(pk.cve_text(pk.parse_updateinfo_scan(self.UPDATEINFO_OUT)), "4 CVEs with a fix (2 high)")

    def run_updateinfo_scan(self, dnf):
        """UPDATEINFO_SCAN under bash, a fake dnf (<dnf>, a bash script body) and cloud-init first on PATH:
        (exit code, stdout, stderr, the dnf command lines it ran)."""
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "dnf.log")
            for name, body in (("dnf", f'echo "$*" >> {shlex.quote(log)}\n{dnf}'), ("cloud-init", "exit 0")):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(f"#!/bin/bash\n{body}\n")
                os.chmod(os.path.join(d, name), 0o755)
            r = subprocess.run(["bash"], input=pk.UPDATEINFO_SCAN, capture_output=True, text=True, timeout=30,
                               env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}"})
            with open(log, encoding="utf-8") if os.path.exists(log) else io.StringIO() as f:
                return r.returncode, r.stdout, r.stderr, f.read().splitlines()

    def test_the_updateinfo_scan_script(self):
        """It refreshes the metadata, counts every security advisory line known, then lists the lacking ones' CVEs; a
        dnf that fails fails the scan (recorded as unknown), never an empty, clean-looking list."""
        known = "".join(f"RLSA-2026:{i} Important/Sec. p{i}-1-1.el10.x86_64\n" for i in range(812))
        lacking = "".join(x + "\n" for x in self.UPDATEINFO_OUT.splitlines()[1:-1])
        dnf = (f'case "$*" in *--all*) printf %s {shlex.quote(known)};; '
               f'*--with-cve*) printf %s {shlex.quote(lacking)};; *) exit 9;; esac')
        code, out, err, calls = self.run_updateinfo_scan(dnf)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, self.UPDATEINFO_OUT)
        self.assertEqual(calls, ["-q --refresh updateinfo list --all --security",
                                 "-q updateinfo list --security --with-cve"])
        self.assertEqual(pk.parse_updateinfo_scan(out)["fixable"], 4)
        code, out, _, _ = self.run_updateinfo_scan('case "$*" in *--all*) echo "Error: no metadata" >&2; exit 1;; esac')
        self.assertNotEqual(code, 0)
        self.assertNotIn("end", out)
        code, out, _, _ = self.run_updateinfo_scan('case "$*" in *--with-cve*) exit 1;; esac')
        self.assertNotEqual(code, 0, "the lacking list failing fails the scan")
        code, out, _, _ = self.run_updateinfo_scan("exit 0")   # dnf read no updateinfo: exit 0, nothing listed
        self.assertEqual((code, out), (0, "updateinfo 0\nend\n"))
        with self.assertRaisesRegex(ValueError, "fewer than 100"):
            pk.parse_updateinfo_scan(out)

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

    def test_the_ubuntu_26_04_template_is_its_own_package(self):
        """Proxmox's Ubuntu 26.04 template (26.04-1 in aplinfo-pve-9.dat, checked 2026-12-17): its own package, never
        24.04's or 26.10's, and Ubuntu 26.04's own security index."""
        rows = [{"package": f"ubuntu-{r}-standard", "version": f"{r}-1", "sha512sum": c * 128,
                 "location": f"system/ubuntu-{r}-standard_{r}-1_amd64.tar.zst"}
                for r, c in (("24.04", "5"), ("26.04", "6"), ("26.10", "7"))]
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "pvesh_json", lambda *a: rows):
            got = pk.resolve("ubuntu-26.04-standard")
        self.assertEqual(got, {"version": "26.04-1", "file": "ubuntu-26.04-standard_26.04-1_amd64.tar.zst",
                               "sha512": "6" * 128})
        p = pk.BUILTIN["ubuntu-26.04-standard"]
        self.assertEqual((p.kind, p.distro, p.security, p.scanner, p.snapd),
                         ("lxc", "ubuntu", "ubuntu-resolute-security", "ubuntu-oval", False))
        self.assertIsNone(pk.parent_of_file("ubuntu-26.10-standard_26.10-1_amd64.tar.zst"), "26.10 is no parent's")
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
        profile has every field: scripts non-empty (kernel_boots and old_kernels may be "", none), the callables
        callable. deb's is what the build ran before."""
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
                                    else isinstance(v, str) and (v.strip() or field.name in ("kernel_boots",
                                                                                         "old_kernels", "bootstrap")))
        deb = pk.FAMILIES["deb"]
        self.assertEqual((deb.upgrade, deb.seal, deb.seal_lxc, deb.package_list, deb.owned_check, deb.no_updates,
                          deb.test_hold), (pk.UPGRADE, pk.SEAL, pk.SEAL_LXC, pk.PACKAGE_LIST, pk.OWNED_CHECK,
                                           pk.NO_UPDATES, pk.TEST_HOLD_APT))
        self.assertEqual(deb.upgrade_what, "apt full-upgrade")
        self.assertEqual(deb.cmp("1.0-1", "1.0-2"), -1)
        rpm = pk.FAMILIES["rpm"]
        self.assertEqual((rpm.upgrade, rpm.seal, rpm.seal_lxc, rpm.package_list, rpm.owned_check, rpm.no_updates,
                          rpm.test_hold), (pk.UPGRADE_DNF, pk.SEAL_DNF, pk.SEAL_LXC_DNF, pk.RPM_PACKAGE_LIST,
                                           pk.OWNED_CHECK_RPM, pk.NO_UPDATES_DNF, pk.TEST_HOLD_DNF))
        self.assertEqual((rpm.upgrade_what, rpm.owner_tool), ("dnf upgrade", "rpm -qa"))
        self.assertEqual(rpm.cmp("1:1.0-1", "2.0-1"), 1, "rpm's order: the epoch first")
        self.assertEqual({pk.BUILTIN[p].family for p in ("almalinux-10-genericcloud", "almalinux-10-standard")},
                         {"rpm"})
        for name, fam in pk.FAMILIES.items():   # every script is bash
            for field in ("upgrade", "seal", "seal_lxc", "package_list", "owned_check", "no_updates", "test_hold"):
                with self.subTest(family=name, script=field):
                    r = subprocess.run(["bash", "-n"], input=getattr(fam, field), capture_output=True, text=True,
                                       timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
        for p in pk.BUILTIN:
            self.assertIs(pk.family_of(p), pk.FAMILIES[pk.BUILTIN[p].family], p)

    def test_an_unknown_distribution_adds_nothing(self):
        """A parent whose distribution has no entry in NO_UPDATES_DISTRO or BASELINE_SKIP_LXC_NET gets its family's
        no-updates step and the container skips alone, never a KeyError."""
        ct = pk.BUILTIN["debian-13-standard"]
        with mock.patch.dict(pk.BUILTIN, {ct.name: dataclasses.replace(ct, distro="nosuch")}):
            self.assertEqual(pk.no_updates(ct.name, {}), pk.FAMILIES[ct.family].no_updates)
            self.assertEqual(pk.baseline_skip({"parent": ct.name}, False), pk.BASELINE_SKIP + pk.BASELINE_SKIP_LXC)

    def test_almalinux_cloud_parent_from_a_flat_listing(self):
        """AlmaLinux's: every build's file side by side in one directory (never its -latest alias, its ext4 variant or
        another image), the one CHECKSUM (sha256, coreutils' format) beside them; cached under its own name."""
        p = pk.BUILTIN["almalinux-10-genericcloud"]
        names = ("AlmaLinux-10-GenericCloud-10.3-20261116.0.x86_64.qcow2",
                 "AlmaLinux-10-GenericCloud-10.3-20261207.0.x86_64.qcow2",
                 "AlmaLinux-10-GenericCloud-ext4-10.4-20261231.0.x86_64.qcow2",
                 "AlmaLinux-10-GenericCloud-ext4-latest.x86_64.qcow2",
                 "AlmaLinux-10-GenericCloud-latest.x86_64.qcow2",
                 "AlmaLinux-10-OpenNebula-10.4-20261231.0.x86_64.qcow2", "CHECKSUM", "CHECKSUM.asc")
        index = '<a href="../">../</a>' + "".join(f'<a href="{n}">{n}</a>' for n in names)
        self.assertEqual(pk.parse_cloud_index(index, p.build_re, p.folder, p.file), "10.3-20261207.0")
        with self.assertRaisesRegex(ValueError, "no build files"):
            pk.parse_cloud_index('<a href="AlmaLinux-10-GenericCloud-latest.x86_64.qcow2">x</a>', p.build_re, "",
                                 p.file)
        f = "AlmaLinux-10-GenericCloud-10.3-20261207.0.x86_64.qcow2"
        sums = "".join(f"{c * 64}  {n}\n" for c, n in zip("abcdef", names[:6]))
        pages = {p.index: index, f"{p.index}CHECKSUM": sums, f"{p.index}CHECKSUM.asc": "sig"}
        checked = []
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__), \
                mock.patch.object(pk, "fetch_raw", lambda u: pages[u].encode()), \
                mock.patch.object(pk, "verify_signed", lambda *a: checked.append(a)):   # SignedSums checks it
            got = pk.resolve("almalinux-10-genericcloud")
        self.assertEqual(checked, [(p, sums.encode(), b"sig")])
        self.assertEqual(got, {"version": "10.3-20261207.0", "file": f, "url": p.index + f, "sha256": "b" * 64})
        self.assertEqual(pk.parent_of_file(f).name, p.name)
        for name in names[2:] + ("AlmaLinux-10-GenericCloud-10.3-20261207.0.x86_64.raw",):
            self.assertIsNone(pk.parent_of_file(name), name)
        self.assertEqual(pk.safe_version(got["version"]), "10.3-20261207.0")
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner, p.snapd),
                         ("vm", "rpm", "almalinux", "almalinux-security", "almalinux-oval", False))

    def test_the_almalinux_template_is_an_xz_tarball_from_the_same_index(self):
        """Proxmox's AlmaLinux 10 template (almalinux-10-default, as aplinfo-pve-9.dat lists it, checked 2026-12-16):
        an xz tarball, its version a date; the parent's name is almalinux-10-standard, the package Proxmox's."""
        sha = "8" * 128
        rows = [{"package": "almalinux-10-default", "version": "20250930", "sha512sum": sha,
                 "location": "system/almalinux-10-default_20250930_amd64.tar.xz"},
                {"package": "almalinux-9-default", "version": "20240911", "sha512sum": "9" * 128,
                 "location": "system/almalinux-9-default_20240911_amd64.tar.xz"},
                {"package": "almalinux-10-default", "version": "20991231", "sha512sum": "7" * 128,
                 "location": "system/almalinux-10-default_20991231_arm64.tar.xz"}]   # another architecture
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "pvesh_json", lambda *a: rows):
            got = pk.resolve("almalinux-10-standard")
        self.assertEqual(got, {"version": "20250930", "file": "almalinux-10-default_20250930_amd64.tar.xz",
                               "sha512": sha})
        p = pk.BUILTIN["almalinux-10-standard"]
        self.assertEqual(pk.parent_of_file(got["file"]).name, p.name)
        self.assertIsNone(pk.parent_of_file("almalinux-10-default_20250930_amd64.tar.zst"))
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner),
                         ("lxc", "rpm", "almalinux", "almalinux-security", "almalinux-oval"))
        self.assertEqual(pk.no_updates(p.name, {}), pk.NO_UPDATES_DNF, "dnf's timers; no snapd")
        self.assertEqual(pk.no_updates(p.name, {"keepAutoUpdates": True}), pk.KEEP_AUTO_UPDATES)

    def test_almalinux_baseline_skips(self):
        """A container's: NetworkManager's eth0 keyfile and /etc/sysconfig/network (Proxmox's CentOS.pm writes both
        at each start); a VM's: cloud-init's keyfile for any interface and NetworkManager's resolv.conf. A keyfile of
        the site's own, or one deeper down, is still audited."""
        ct = pk.baseline_skip({"parent": "almalinux-10-standard"}, False)
        self.assertEqual(ct, pk.BASELINE_SKIP + ("/etc/NetworkManager/system-connections/eth0.nmconnection",
                                                 "/etc/sysconfig/network") + pk.BASELINE_SKIP_LXC)
        vm = pk.baseline_skip({"parent": "almalinux-10-genericcloud", "baselineSkip": ["/etc/x/y"]}, True)
        self.assertEqual(vm, pk.BASELINE_SKIP + pk.BASELINE_SKIP_VM_DISTRO["almalinux"] + ("/etc/x/y",))
        for path in ("/etc/NetworkManager/system-connections/cloud-init-eth0.nmconnection",
                     "/etc/NetworkManager/system-connections/cloud-init-ens18.nmconnection", "/etc/resolv.conf"):
            self.assertTrue(pk.match_skip(path, vm), path)
        for path in ("/etc/NetworkManager/system-connections/mine.nmconnection",
                     "/etc/NetworkManager/system-connections/x/cloud-init-eth0.nmconnection",
                     "/etc/NetworkManager/NetworkManager.conf", "/etc/sysconfig/network-scripts/ifcfg-eth0"):
            self.assertFalse(pk.match_skip(path, vm + ct), path)
        self.assertEqual(pk.baseline_skip({"parent": "debian-13-genericcloud"}, True), pk.BASELINE_SKIP,
                         "Debian's VM skips unchanged")

    def test_rocky_cloud_parent_from_a_flat_listing(self):
        """Rocky Linux's: every build's files side by side in one directory, the GenericCloud Base image the parent
        (never its LVM variant, a .latest alias, another image or a file's own .CHECKSUM), the one CHECKSUM (sha256,
        BSD style) beside them, verified before it's read; cached under its own name."""
        p = pk.BUILTIN["rocky-10-genericcloud"]
        names = ("Rocky-10-GenericCloud-Base-10.2-20260525.0.x86_64.qcow2",
                 "Rocky-10-GenericCloud-Base-10.3-20261112.0.x86_64.qcow2",
                 "Rocky-10-GenericCloud-Base-10.3-20261112.0.x86_64.qcow2.CHECKSUM",
                 "Rocky-10-GenericCloud-LVM-10.4-20270101.0.x86_64.qcow2",
                 "Rocky-10-GenericCloud-Base.latest.x86_64.qcow2", "Rocky-10-GenericCloud.latest.x86_64.qcow2",
                 "Rocky-10-EC2-Base-10.4-20270101.0.x86_64.qcow2", "CHECKSUM", "CHECKSUM.asc")
        index = '<a href="../">../</a>' + "".join(f'<a href="{n}">{n}</a>' for n in names)
        self.assertEqual(pk.parse_cloud_index(index, p.build_re, p.folder, p.file), "10.3-20261112.0")
        with self.assertRaisesRegex(ValueError, "no build files"):
            pk.parse_cloud_index('<a href="Rocky-10-GenericCloud-Base.latest.x86_64.qcow2">x</a>', p.build_re, "",
                                 p.file)
        f = names[1]
        sums = "".join(f"# {n}: 1 bytes\nSHA256 ({n}) = {c * 64}\n" for c, n in zip("abcdef", names[:7]))
        pages = {p.index: index, f"{p.index}CHECKSUM": sums, f"{p.index}CHECKSUM.asc": "sig"}
        checked = []
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", pages.__getitem__), \
                mock.patch.object(pk, "fetch_raw", lambda u: pages[u].encode()), \
                mock.patch.object(pk, "verify_signed", lambda *a: checked.append(a)):   # SignedSums checks it
            got = pk.resolve("rocky-10-genericcloud")
        self.assertEqual(checked, [(p, sums.encode(), b"sig")])
        self.assertEqual(got, {"version": "10.3-20261112.0", "file": f, "url": p.index + f, "sha256": "b" * 64})
        self.assertEqual(pk.parent_of_file(f).name, p.name)
        for name in names[2:]:
            self.assertIsNone(pk.parent_of_file(name), name)
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner, p.snapd),
                         ("vm", "rpm", "rocky", "rocky-security", "rocky-updateinfo", False))
        self.assertEqual(pk.no_updates(p.name, {}), pk.NO_UPDATES_DNF, "dnf's timers; no snapd")

    def test_the_rocky_template_from_the_same_index(self):
        """Proxmox's Rocky Linux 10 template (rockylinux-10-default, as aplinfo-pve-9.dat lists it, checked
        2026-12-17): an xz tarball, its version a date; the parent's name is rocky-10-standard."""
        sha = "8" * 128
        rows = [{"package": "rockylinux-10-default", "version": "20251001", "sha512sum": sha,
                 "location": "system/rockylinux-10-default_20251001_amd64.tar.xz"},
                {"package": "rockylinux-9-default", "version": "20240912", "sha512sum": "9" * 128,
                 "location": "system/rockylinux-9-default_20240912_amd64.tar.xz"}]
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "pvesh_json", lambda *a: rows):
            got = pk.resolve("rocky-10-standard")
        self.assertEqual(got, {"version": "20251001", "file": "rockylinux-10-default_20251001_amd64.tar.xz",
                               "sha512": sha})
        p = pk.BUILTIN["rocky-10-standard"]
        self.assertEqual(pk.parent_of_file(got["file"]).name, p.name)
        self.assertIsNone(pk.parent_of_file("rockylinux-9-default_20240912_amd64.tar.xz"))
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner),
                         ("lxc", "rpm", "rocky", "rocky-security", "rocky-updateinfo"))
        self.assertEqual(pk.no_updates(p.name, {}), pk.NO_UPDATES_DNF)

    def test_rocky_baseline_skips_are_almalinuxs(self):
        """The same EL10 NetworkManager and Proxmox CentOS.pm files as AlmaLinux's, for a container and a VM."""
        ct = pk.baseline_skip({"parent": "rocky-10-standard"}, False)
        self.assertEqual(ct, pk.baseline_skip({"parent": "almalinux-10-standard"}, False))
        self.assertIn("/etc/sysconfig/network", ct)
        vm = pk.baseline_skip({"parent": "rocky-10-genericcloud"}, True)
        self.assertEqual(vm, pk.BASELINE_SKIP + pk.BASELINE_SKIP_VM_DISTRO["rocky"])
        self.assertTrue(pk.match_skip("/etc/NetworkManager/system-connections/cloud-init-eth0.nmconnection", vm))

    def test_el10_vm_first_boot_files_arent_skipped_by_path(self):
        """What EL10's cloud-init writes at a VM guest's first boot (https://github.com/sethkor/pvebakery/issues/168):
        none of it skipped by a path any more: not its NetworkManager drop-in (the seal writes it with cloud-init's
        content, NM_DROPIN_DNF, https://github.com/sethkor/pvebakery/issues/189), not another drop-in,
        not /etc/locale.conf (login shells evaluate it: the seal writes it instead, LOCALE_DNF), not kdump's initramfs
        (the seal masks kdump instead), not rpm's sqlite-shm (under a directory named like code, which no path skip
        reaches: it has its own rule, below), and nothing for a container."""
        for parent in ("rocky-10-genericcloud", "almalinux-10-genericcloud"):
            with self.subTest(parent):
                vm = pk.baseline_skip({"parent": parent}, True)
                for path in ("/etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf", "/etc/locale.conf",
                             "/etc/NetworkManager/conf.d/30-cloud-init-x/y.conf",
                             "/etc/NetworkManager/conf.d/30-cloud-init-other.conf",
                             "/etc/NetworkManager/conf.d/90-site.conf", "/etc/NetworkManager/NetworkManager.conf",
                             "/boot/initramfs-6.12.0-55.el10.x86_64kdump.img",
                             "/usr/lib/sysimage/rpm/rpmdb.sqlite-shm", "/usr/lib/sysimage/rpm/rpmdb.sqlite"):
                    self.assertFalse(pk.match_skip(path, vm), path)
        ct = pk.baseline_skip({"parent": "rocky-10-standard"}, False)
        self.assertFalse(pk.match_skip("/etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf", ct))

    RPMDB = "/usr/lib/sysimage/rpm/rpmdb.sqlite"
    # A real empty WAL's index, as SQLite 3.55 wrote it for a read-only open of a WAL database whose -wal was empty:
    # both header copies (iVersion 3007000, isInit 1, aCksum), the checkpoint information (read marks 1 to 4 unused),
    # then a zero hash table, 32 KiB in all.
    WAL_HDR = bytes.fromhex("18e22d00000000000000000001000000000000000000000000000000"
                            "000000000000000000000000380718063593db09")
    INDEX = WAL_HDR * 2 + bytes.fromhex("0000000000000000" + "ff" * 16 + "00" * 16) + bytes(32768 - 136)
    RECORDED = {RPMDB: "f 644 0 0", RPMDB + "-wal": "f 644 0 0", "/usr/lib/libfoo.so": "f 755 0 0",
                "/usr/bin/x.sqlite": "f 755 0 0"}

    def test_el10_vms_have_rpms_shm_rule_and_nothing_else_does(self):
        """https://github.com/sethkor/pvebakery/issues/168: an AlmaLinux or Rocky Linux VM's baseline carries one
        skip-shm rule, rpm's -shm by its exact path; a container's and every other distribution's carry none."""
        for parent in ("rocky-10-genericcloud", "almalinux-10-genericcloud"):
            self.assertEqual(pk.baseline_skip_shm({"parent": parent}, True), (self.RPMDB + "-shm",), parent)
        for parent, vm in (("rocky-10-standard", False), ("almalinux-10-standard", False),
                           ("debian-13-genericcloud", True), ("alpine-3.25-cloudinit", True)):
            self.assertEqual(pk.baseline_skip_shm({"parent": parent}, vm), (), parent)
        for rules in pk.BASELINE_SKIP_SHM_VM_DISTRO.values():
            for r in rules:
                self.assertRegex(r, pk.SHM_RULE, "an exact path ending -shm")
                self.assertNotRegex(r, r"[*?]", "no wildcards")
        for bad in ("/usr/lib/*-shm", "/usr/lib/rpm?-shm", "/usr/lib/../bin/x-shm", "/usr/lib/x.sqlite",
                    "usr/lib/x-shm", "/usr/lib/x-shm/"):
            self.assertIsNone(pk.SHM_RULE.fullmatch(bad), bad)

    def test_the_shm_rule_passes_only_that_file_as_its_database(self):
        """match_skip_shm passes rpm's -shm only while it's a regular file with exactly its database's recorded mode,
        owner and group, none of them executable, and its content an empty WAL's index; nothing else may pass."""
        rules, shm = pk.BASELINE_SKIP_SHM_VM_DISTRO["rocky"], self.RPMDB + "-shm"
        self.assertTrue(pk.match_skip_shm(shm, "f 644 0 0", rules, self.RECORDED, self.INDEX))
        for head, why in (("l 777 0 0", "a symlink"), ("d 755 0 0", "a directory"), ("f 755 0 0", "executable"),
                          ("f 744 0 0", "executable by its owner (and so not its database's mode)"),
                          ("f 4644 0 0", "setuid"),
                          ("f 2644 0 0", "setgid"), ("f 1644 0 0", "sticky"), ("f 600 0 0", "another mode"),
                          ("f 666 0 0", "another mode, wider"), ("f 644 1000 0", "another owner"),
                          ("f 644 0 1000", "another group"), ("p 644 0 0", "a fifo"), ("c 644 0 0", "a device")):
            self.assertFalse(pk.match_skip_shm(shm, head, rules, self.RECORDED, self.INDEX), why)
        for path in ("/usr/lib/sysimage/rpm/other.sqlite-shm", "/var/lib/rpm/rpmdb.sqlite-shm",
                     "/usr/lib/sysimage/rpm/sub/rpmdb.sqlite-shm", "/usr/lib/sysimage/rpm/rpmdb.sqlite-wal",
                     self.RPMDB, "/usr/lib/libfoo.so", "/usr/lib/sysimage/rpm/rpmdb.sqlite-shm/x",
                     "/usr/lib/sysimage/rpm//rpmdb.sqlite-shm", "/usr/lib/sysimage/rpm/RPMDB.SQLITE-SHM"):
            self.assertFalse(pk.match_skip_shm(path, "f 644 0 0", rules, self.RECORDED, self.INDEX), path)
        self.assertFalse(pk.match_skip_shm(shm, "f 644 0 0", (), self.RECORDED, self.INDEX), "no rule, no pass")
        self.assertFalse(pk.match_skip_shm(shm, "f 644 0 0", rules, {}, self.INDEX), "no database in the baseline")
        for db in ("f 755 0 0", "l 777 0 0", "d 644 0 0", "f 4644 0 0"):
            guest = "f " + db.split(" ", 1)[1]   # the -shm with the database's own mode, owner and group
            self.assertFalse(pk.match_skip_shm(shm, guest, rules, {self.RPMDB: db}, self.INDEX),
                             f"a database recorded as {db}")
        # a rule a baseline holds that isn't an exact -shm path never passes anything, even with its "database"
        self.assertFalse(pk.match_skip_shm("/usr/bin/x.sqlite-shm", "f 755 0 0", ("/usr/bin/x.sqlite-shm",),
                                           self.RECORDED, self.INDEX), "an executable database's -shm")
        self.assertFalse(pk.match_skip_shm("/usr/lib/libfoo.so", "f 755 0 0", ("/usr/lib/libfoo.so",),
                                           {"/usr/lib/libfoo.so"[:-4]: "f 755 0 0"}, self.INDEX), "not a -shm path")

    def test_the_shm_rule_passes_only_an_empty_wals_index(self):
        """match_skip_shm passes rpm's -shm only while its bytes are exactly an empty WAL's index (wal_index_empty,
        https://www.sqlite.org/walformat.html): any other size, header, frame count, checkpoint state or a byte in the
        hash table is reported, so root can't keep data there. Only read marks 1 to 4 may vary, each 0 or unused,
        and the salts a restarted WAL's header has (the next test)."""
        rules, shm = pk.BASELINE_SKIP_SHM_VM_DISTRO["rocky"], self.RPMDB + "-shm"

        def passes(data):
            return pk.match_skip_shm(shm, "f 644 0 0", rules, self.RECORDED, data)

        def put(offset, value):
            return self.INDEX[:offset] + value + self.INDEX[offset + len(value):]

        self.assertTrue(passes(self.INDEX))
        self.assertEqual(pk.WAL_INDEX_HDR, self.WAL_HDR, "the header SQLite wrote, checksum included")
        for marks in ("00" * 16, "00000000" + "ff" * 12, "ff" * 8 + "00" * 8):
            self.assertTrue(passes(put(104, bytes.fromhex(marks))), f"read marks 1 to 4: {marks}")
        for data, why in ((None, "not read"), (b"", "empty"), (self.INDEX[:136], "the header alone"),
                          (self.INDEX[:-1], "a byte short"), (self.INDEX + bytes(32768), "a second block"),
                          (self.INDEX + b"\0", "a byte more"), (bytearray(self.INDEX), "not bytes"),
                          (self.INDEX.decode("latin-1"), "a str")):
            self.assertFalse(passes(data), why)
        for offset, value, why in (
                (0, (3007001).to_bytes(4, "little"), "another iVersion"),
                (0, (3007000).to_bytes(4, "big"), "big-endian"),
                (4, b"\1", "padding not zero"), (8, b"\1", "iChange"), (12, b"\0", "not initialised"),
                (13, b"\1", "big-endian checksums"), (14, b"\0\x10", "a page size"),
                (16, b"\1", "a frame in the WAL"), (20, b"\1", "a page count"), (24, b"\1", "a frame checksum"),
                (32, b"\1", "a salt"), (40, b"\0", "a bad checksum"), (56, b"\1", "the second copy differs"),
                (96, b"\1", "nBackfill"), (100, b"\1", "read mark 0"), (104, b"\1\0\0\0", "read mark 1 at frame 1"),
                (116, b"\xfe", "read mark 4 neither 0 nor unused"), (120, b"\1", "a lock byte"),
                (128, b"\1", "nBackfillAttempted"), (132, b"\1", "the reserved bytes"),
                (136, b"\1", "a page number in the hash table"), (32767, b"\1", "the last byte"),
                (1000, b"hidden data", "data in the hash table")):
            self.assertFalse(passes(put(offset, value)), why)
        # a header whose own checksum is right but whose fields aren't an empty WAL's still doesn't pass
        hdr = self.WAL_HDR[:16] + (5).to_bytes(4, "little") + self.WAL_HDR[20:40]
        hdr += pk.wal_checksum(hdr)
        self.assertFalse(passes(hdr * 2 + self.INDEX[96:]), "five frames, checksum right")
        # the -shm's mode, owner and group still count with a genuine index
        self.assertFalse(pk.match_skip_shm(shm, "f 755 0 0", rules, self.RECORDED, self.INDEX), "executable")

    # The header an AlmaLinux 10 guest's SQLite 3.46 left after `rpm --initdb`, a read-write open that changed nothing
    # (measured 2027-01-02): the first salt 1, the second random, and the checksum over them. Its read marks were
    # measured too: mark 1 zero, marks 2 to 4 unused, as wal.c's restart sets them.
    SALTED_HDR = bytes.fromhex("18e22d00000000000000000001000000000000000000000000000000"
                               "00000000000000013184cc18380718076617a823")

    def test_the_shm_rule_passes_a_restarted_wals_index(self):
        """wal_index_empty's second header form: the salts of a WAL restarted once. Only the second salt is free, and
        only with its own checksum and in both copies; any other salts, or frames, are still reported."""
        def passes(first, second=None, rest=self.INDEX[96:]):
            data = first + (first if second is None else second) + rest
            return pk.match_skip_shm(self.RPMDB + "-shm", "f 644 0 0", pk.BASELINE_SKIP_SHM_VM_DISTRO["rocky"],
                                     self.RECORDED, data)

        def header(salts, base=self.WAL_HDR[:32]):
            return base + salts + pk.wal_checksum(base + salts)

        marks = bytes(8) + bytes(4) + b"\xff" * 12 + bytes(16)   # the guest's read marks
        self.assertTrue(passes(self.SALTED_HDR, rest=marks + self.INDEX[136:]), "the guest's header and read marks")
        self.assertEqual(header(self.SALTED_HDR[32:40]), self.SALTED_HDR, "the checksum SQLite wrote")
        for salt in (bytes(4), b"\xff" * 4, b"\0\0\0\1"):
            self.assertTrue(passes(header(b"\0\0\0\1" + salt)), f"any second salt: {salt.hex()}")
        other = header(b"\0\0\0\1\1\2\3\4")
        for first, second, why in (
                (self.SALTED_HDR[:40] + self.WAL_HDR[40:], None, "the unsalted header's checksum"),
                (self.SALTED_HDR[:47] + b"\x22", None, "a checksum one bit off"),
                (self.SALTED_HDR[:36] + b"\x32" + self.SALTED_HDR[37:], None, "another salt, its checksum not redone"),
                (self.SALTED_HDR, other, "two valid copies that differ"),
                (self.SALTED_HDR, self.WAL_HDR, "the second copy unsalted"),
                (self.WAL_HDR, self.SALTED_HDR, "the first copy unsalted"),
                (header(bytes(4) + b"\x31\x84\xcc\x18"), None, "first salt 0, second not"),
                (header(b"\0\0\0\2\x31\x84\xcc\x18"), None, "first salt 2"),
                (header(b"\1\0\0\0\x31\x84\xcc\x18"), None, "first salt 1, little-endian"),
                (header(self.SALTED_HDR[32:40], self.WAL_HDR[:16] + b"\5\0\0\0" + self.WAL_HDR[20:32]), None,
                 "five frames, checksum right"),
                (header(self.SALTED_HDR[32:40], self.WAL_HDR[:8] + b"\1\0\0\0" + self.WAL_HDR[12:32]), None,
                 "iChange, checksum right")):
            self.assertFalse(passes(first, second), why)
        for offset, why in ((0, "nBackfill"), (4, "read mark 0"), (24, "a lock byte"), (32, "nBackfillAttempted"),
                            (40, "a page number in the hash table"), (32671, "the last byte")):
            rest = self.INDEX[96:96 + offset] + b"\1" + self.INDEX[97 + offset:]
            self.assertFalse(passes(self.SALTED_HDR, rest=rest), why)

    def test_deb_and_rpm_vm_seals_empty_the_builds_logs(self):
        """SEAL_LOGS: every log emptied but still there, archived journals gone, the live journal left to journald;
        an image with no persistent journal is fine. Last in the seal, so the seal's own steps' lines go too."""
        for seal in (pk.SEAL, pk.SEAL_DNF):
            self.assertIn(pk.SEAL_LOGS, seal)
            self.assertNotIn("--vacuum", seal, "deletes nothing once the machine ID is cleared")
            self.assertLess(seal.index("cloud-init clean"), seal.index(pk.SEAL_LOGS))
        self.assertLess(pk.SEAL_DNF.index(pk.RESTORECON), pk.SEAL_DNF.index(pk.SEAL_LOGS))
        for journal in (True, False):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as d:
                files = ["messages", "audit/audit.log", "dnf.rpm.log"]
                live = ["journal/abc/system.journal"] if journal else []
                old = ["journal/abc/system@1-2-3.journal", "journal/abc/user-1000@1-2.journal~"] if journal else []
                for name in files + live + old:
                    os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
                    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                        f.write("a line of the build's\n")
                script = "set -eu\njournalctl() { return 1; }\n" + pk.SEAL_LOGS.replace("/var/log", d)
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                sizes = {os.path.relpath(os.path.join(p, n), d): os.path.getsize(os.path.join(p, n))
                         for p, _, names in os.walk(d) for n in names}
                self.assertEqual({n for n, s in sizes.items() if not s}, set(files))
                self.assertEqual({n for n, s in sizes.items() if s}, set(live))

    def test_a_baseline_refuses_a_shm_rule_that_isnt_an_exact_shm_path(self):
        """record_baseline fails the build, before any baseline, for a skip-shm rule with a wildcard or not ending
        -shm (the rules are built in: a bad one is a bug, never something to record)."""
        class Inst:
            def exec_large(self, *a):
                raise AssertionError("never read")
        for bad in (("/usr/lib/*-shm",), ("/usr/bin/x",), ("/usr/lib/sysimage/rpm/rpmdb.sqlite-shm", "lib/x-shm")):
            with self.assertRaises(pk.BuildFailed, msg=bad):
                pk.record_baseline(Inst(), None, skip_shm=bad)

    def test_resolved_versions_are_debian_version_characters_only(self):
        self.assertEqual(pk.safe_version("2.1.292-1"), "2.1.292-1")
        for v in ("10.3-20261207.0", "20250930"):   # AlmaLinux's cloud build and template version
            self.assertEqual(pk.safe_version(v), v)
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

    def test_a_task_id_that_cant_be_read_isnt_a_finished_task(self):
        """Output naming a task whose ID the pattern misses raises; output with none is a foreground run's log."""
        for out, ok in (("downloading\ndone\n", True), ("UPID:node1:0001:root@pam\n", False)):
            with self.subTest(out=out), mock.patch.object(pk, "pvesh", return_value=out), \
                    mock.patch.object(pk, "pvesh_json", side_effect=AssertionError("nothing to poll")):
                if ok:
                    pk.run_task("node1", ("create", "/x"), 3)
                else:
                    with self.assertRaisesRegex(RuntimeError, "ID can't be read"):
                        pk.run_task("node1", ("create", "/x"), 3)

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

    def test_unverified_source_waits_and_says_unverified(self):
        d, r = self.one({}, sources={"debian-13-genericcloud": {"error": "Unverified: x", "unverified": True}})
        self.assertEqual(d, "waiting")
        self.assertIn("debian-13-genericcloud unverified: Unverified: x", r)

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

    def test_dry_run_says_unverified_for_an_unverified_source(self):
        """The per-source line names an unverified source as the plan's reasons do, not as unreachable."""
        srcs = {**SOURCES, "debian-13-genericcloud": {"error": "Unverified: x", "unverified": True}}
        rc, out = self.run_cli("run", "--dry-run", "--state", "/nonexistent", "--sources-file", self.json_file(srcs),
                               "--now", "2026-10-16T12:00", "hello")
        self.assertEqual(rc, 0, self.err)
        self.assertIn("source debian-13-genericcloud: unverified (Unverified: x)", out)
        self.assertNotIn("unreachable", out)
        srcs["debian-13-genericcloud"] = {"error": "OSError: timed out"}
        rc, out = self.run_cli("run", "--dry-run", "--state", "/nonexistent", "--sources-file", self.json_file(srcs),
                               "--now", "2026-10-16T12:00", "hello")
        self.assertIn("source debian-13-genericcloud: unreachable (OSError: timed out)", out)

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
