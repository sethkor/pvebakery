"""Alpine's parents (https://github.com/sethkor/pvebakery/issues/151): the cloud-init image (a flat listing, a bare
per-image .sha512, a signature over the image itself, checked by sqv before any node downloads it) and Proxmox's
alpine-3.24-default template; their secdb security indexes; and the alpine-secdb CVE scan, which matches the test
instance's installed packages against the release's secdb in apk's version order. Fixtures: tests/fixtures/secdb/,
trimmed from Alpine 3.24's secdb (main and community, fetched 2026-12-17) and the package list of Proxmox's
alpine-3.24-default_20261105 template's installed database, as the scan prints it."""
import dataclasses
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from unittest import mock

import bakery
from bakery import pk

SIGNED = os.path.join(bakery.REPO, "tests", "fixtures", "signed-sums")
SECDB = os.path.join(bakery.REPO, "tests", "fixtures", "secdb")
VM, CT = "alpine-3.25-cloudinit", "alpine-3.24-standard"


def fixture(*path, mode="rb"):
    with open(os.path.join(*path), mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        return f.read()


SCAN_OUT = fixture(SECDB, "apk-scan-alpine-3.24-default.txt", mode="r")


def secdb_pages(release="v3.24"):
    """The fixtures as secdb_fetch answers them: {url: bytes}."""
    return {f"https://secdb.alpinelinux.org/{release}/{r}.json": fixture(SECDB, f"v3.24-{r}.json")
            for r in ("main", "community")}


class Parents(unittest.TestCase):
    def test_the_cloud_image_from_its_flat_listing(self):
        """The newest 3.25 cloud-init image by release, then revision (never the -metal- or -tiny- variants, the old
        generic_ names, another release's or a file's .sha512 or .asc); its digest from its own .sha512, a bare
        hash, read over HTTPS (its signature is over the image, so it isn't fetched here: verify_signed_image)."""
        p = pk.BUILTIN[VM]
        names = ("alpine-3.25.0-x86_64-cloudinit-r0.qcow2", "alpine-3.25.1-x86_64-cloudinit-r0.qcow2",
                 "alpine-3.25.1-x86_64-cloudinit-r1.qcow2", "alpine-3.25.1-x86_64-cloudinit-r1.qcow2.sha512",
                 "alpine-3.25.1-x86_64-cloudinit-r1.qcow2.asc", "alpine-3.25.2-x86_64-cloudinit-metal-r0.qcow2",
                 "alpine-3.25.2-x86_64-tiny-r0.qcow2", "alpine-3.26.0-x86_64-cloudinit-r0.qcow2",
                 "generic_alpine-3.25.3-x86_64-cloudinit-r0.qcow2", "alpine-3.25.2-x86_64-cloudinit-r0.vhd")
        index = '<a href="../">../</a>' + "".join(f'<a href="{n}">{n}</a>' for n in names)
        self.assertEqual(pk.parse_cloud_index(index, p.build_re, p.folder, p.file), "3.25.1-x86_64-cloudinit-r1")
        self.assertEqual(pk.parse_cloud_index('<a href="alpine-3.25.9-x86_64-cloudinit-r0.qcow2">x</a>'
                                              '<a href="alpine-3.25.10-x86_64-cloudinit-r0.qcow2">x</a>',
                                              p.build_re, p.folder, p.file), "3.25.10-x86_64-cloudinit-r0")
        f = names[2]
        pages = {p.index: index, f"{p.index}{f}.sha512": "c" * 128 + "\n"}
        fetched = []

        def text(u):
            fetched.append(u)
            return pages[u]
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "fetch", text), \
                mock.patch.object(pk, "fetch_raw", lambda u: self.fail(f"{u}: no raw fetch here")):
            got = pk.resolve(VM)
        self.assertEqual(got, {"version": "3.25.1-x86_64-cloudinit-r1", "file": f, "url": p.index + f,
                               "sha512": "c" * 128})
        self.assertEqual(fetched, [p.index, f"{p.index}{f}.sha512"], "no signature fetched by resolve")
        self.assertIs(pk.parent_of_file(f), p)
        for name in names[3:]:
            self.assertIsNone(pk.parent_of_file(name), name)
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner, p.snapd, p.signs, p.checksum),
                         ("vm", "apk", "alpine", "alpine-3.25-security", "alpine-secdb", False, "image", "sha512"))
        self.assertEqual(pk.no_updates(p.name, {}), pk.NO_UPDATES_APK)
        self.assertTrue(all("/v3.25/" in u for u in pk.SECURITY[p.security].urls))

    def test_a_per_image_checksum_file_that_isnt_one_digest_fails_the_parent(self):
        p = pk.BUILTIN[VM]
        f = "alpine-3.25.1-x86_64-cloudinit-r0.qcow2"
        for sums in ("", "c" * 127 + "\n", "c" * 128 + "\n" + "d" * 128 + "\n", "<html>moved</html>"):
            pages = {p.index: f'<a href="{f}">x</a>', f"{p.index}{f}.sha512": sums}
            with self.subTest(sums=sums[:20]), mock.patch.object(pk, "SOURCES_FIXTURE", None), \
                    mock.patch.object(pk, "fetch", pages.__getitem__), \
                    self.assertRaisesRegex(ValueError, f"{f} has no sha512"):
                pk.resolve(VM)

    def test_bare_digests_only_in_a_files_own_checksum_file(self):
        """parse_sums: a bare digest is the file's own only with bare (a per-image file); a GNU line still reads
        there; in a shared checksum file a bare digest names nothing."""
        d = "a" * 128
        self.assertEqual(pk.parse_sums(d + "\n", "x.qcow2", "sha512", bare=True), d)
        self.assertEqual(pk.parse_sums(f"{d}  x.qcow2\n", "x.qcow2", "sha512", bare=True), d)
        with self.assertRaisesRegex(ValueError, "has no sha512"):
            pk.parse_sums(d + "\n", "x.qcow2", "sha512")
        with self.assertRaisesRegex(ValueError, "has no sha256"):
            pk.parse_sums(d + "\n", "x.qcow2", "sha256", bare=True)

    def test_the_template_is_an_xz_tarball_from_the_same_index(self):
        """Proxmox's Alpine 3.24 template, as aplinfo-pve-9.dat lists it (checked 2026-12-17): alpine-3.24-default,
        an xz tarball whose version is a date, amd64 and arm64 both listed; 3.23's another package."""
        sha = "5f2ab800" + "0" * 120
        text = "".join(
            f"Package: {pkg}\nVersion: {v}\nType: lxc\nOS: alpine\nSection: system\nArchitecture: {a}\n"
            f"Location: system/{pkg}_{v}_{a}.tar.xz\nsha512sum: {s}\n\n"
            for pkg, v, a, s in (("alpine-3.23-default", "20261105", "amd64", "1" * 128),
                                 ("alpine-3.24-default", "20261105", "amd64", sha),
                                 ("alpine-3.24-default", "20261106", "arm64", "2" * 128)))
        self.assertEqual(pk.parse_pve_template(text, "alpine-3.24-default"),
                         {"version": "20261105", "file": "alpine-3.24-default_20261105_amd64.tar.xz", "sha512": sha})
        rows = pk.parse_stanzas(text)
        with mock.patch.object(pk, "SOURCES_FIXTURE", None), mock.patch.object(pk, "pvesh_json", lambda *a: rows):
            got = pk.resolve(CT)
        p = pk.BUILTIN[CT]
        self.assertIs(pk.parent_of_file(got["file"]), p)
        for name in ("alpine-3.23-default_20261105_amd64.tar.xz", "alpine-3.24-default_20261106_arm64.tar.xz",
                     "alpine-3.24-default_20261105_amd64.tar.zst"):
            self.assertIsNone(pk.parent_of_file(name), name)
        self.assertEqual((p.kind, p.family, p.distro, p.security, p.scanner, p.checksum),
                         ("lxc", "apk", "alpine", "alpine-3.24-security", "alpine-secdb", "sha512"))
        self.assertTrue(all("/v3.24/" in u for u in pk.SECURITY[p.security].urls))
        self.assertIn("/etc/network/interfaces", pk.baseline_skip({"parent": CT}, False))

    def test_every_signed_parent_says_what_its_signature_is_over(self):
        """Parent.signs is "sums" or "image": anything else would skip both checks (resolve_parent checks "sums",
        cache_parent "image")."""
        for p in pk.BUILTIN.values():
            with self.subTest(p.name):
                self.assertIn(p.signs, ("sums", "image"))

    def test_alpine_is_a_reserved_source_prefix(self):
        """From BUILTIN: a site's own source can't take a name starting alpine-."""
        self.assertIn("alpine-", pk.RESERVED_SOURCE_PREFIXES)
        self.assertTrue(VM.startswith("alpine-") and CT.startswith("alpine-"))


class SignedImage(unittest.TestCase):
    """verify_signed_image, with real sqv: a published file and its signature by a pinned key (Ubuntu 24.04's
    SHA256SUMS of release-20261213, its signature dearmored) stand in for an image and its .asc, as no Alpine image
    is small enough to keep as a fixture; the Alpine keyring itself is checked by SignedSums in test_plan.py."""
    DATA = os.path.join(SIGNED, "ubuntu-release-20261213-SHA256SUMS")

    def setUp(self):
        for memo in (pk.module("upstream")._verified, pk.module("upstream")._refused):
            memo.clear()
            self.addCleanup(memo.clear)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        ubuntu = pk.BUILTIN["ubuntu-24.04-server-cloudimg"]
        self.p = dataclasses.replace(ubuntu, name="signed-image", checksum="sha512", signs="image",
                                     signature="img-{build}.asc")
        self.data = fixture(self.DATA)
        self.sig = fixture(self.DATA + ".sig")
        self.src = {"version": "1", "file": "img-1", "url": "https://images.example/d/img-1",
                    "sha512": hashlib.sha512(self.data).hexdigest()}
        self.fetches = []

    def check(self, data=None, sig=..., src=None, code=404, length=None):   # sig None: an HTTP <code>
        """<length>: the image's Content-Length, when it isn't <data>'s."""
        pages = {"https://images.example/d/img-1.asc": self.sig if sig is ... else sig}

        def raw(u):
            self.fetches.append(u)
            if pages[u] is None:
                raise urllib.error.HTTPError(u, code, "No", {}, None)
            return pages[u]

        class Response(io.BytesIO):
            headers = {"Content-Length": str(length)} if length is not None else {}

        def stream(u):
            self.fetches.append(u)
            return Response(self.data if data is None else data)
        with mock.patch.object(pk, "fetch_raw", raw), mock.patch.object(pk.module("upstream"), "open_stream", stream):
            pk.verify_signed_image(self.p, src or self.src, 60, self.dir)

    def test_the_image_its_digest_and_its_signature_by_the_pinned_key(self):
        self.check()
        self.assertEqual(self.fetches, ["https://images.example/d/img-1.asc", "https://images.example/d/img-1"])
        self.check()
        self.assertEqual(len(self.fetches), 2, "checked once per process, however many nodes download it")
        self.assertEqual(os.listdir(self.dir), [], "nothing left behind")

    def test_an_image_that_isnt_its_checksum_files_is_refused(self):
        with self.assertRaisesRegex(pk.Unverified, "as fetched has sha512 .* not its checksum file's"):
            self.check(data=self.data + b"x")
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_signature_over_something_else_or_by_another_key_is_refused(self):
        """The digest matches (a checksum file and image swapped together) but the signature isn't over these bytes,
        or is by another key: sqv refuses; and a signature that's missing (404) is unverified, not an outage."""
        other = fixture(SIGNED, "almalinux-10-CHECKSUM.sig")
        with self.assertRaisesRegex(pk.Unverified, r"img-1\.asc doesn't verify img-1"):
            self.check(sig=other)
        changed = self.data.replace(b"0", b"1", 1)
        src = dict(self.src, sha512=hashlib.sha512(changed).hexdigest())
        with self.assertRaisesRegex(pk.Unverified, "doesn't verify"):
            self.check(data=changed, src=src)
        n = len(self.fetches)
        with self.assertRaisesRegex(pk.Unverified, r"img-1\.asc doesn't verify img-1"):
            self.check(sig=other)
        self.assertEqual(len(self.fetches), n, "a refusal stands for the process: the image isn't fetched again")
        pk.module("upstream")._refused.clear()   # the next run's
        with self.assertRaisesRegex(pk.Unverified, r"no img-1\.asc beside its image \(HTTP 404\)"):
            self.check(sig=None)
        self.assertFalse(pk.module("upstream")._verified, "nothing recorded as checked")

    def test_a_truncated_image_is_an_outage_and_fetched_again(self):
        """A connection cut half way (http.client's read1 then just ends): no tampering, so no refusal that stands for
        every node in the run."""
        whole = len(self.data)
        with self.assertRaisesRegex(OSError, f"cut short: 100 of {whole} bytes"):
            self.check(data=self.data[:100], length=whole)
        self.assertEqual(os.listdir(self.dir), [])
        self.check(length=whole)
        self.assertEqual(len(self.fetches), 4, "asked for again, and passed")

    def test_a_signature_refused_with_another_client_error_is_unverified(self):
        for code in (401, 403, 410):
            pk.module("upstream")._refused.clear()
            with self.subTest(code=code), self.assertRaisesRegex(pk.Unverified, rf"\(HTTP {code}\)"):
                self.check(sig=None, code=code)

    def test_a_signature_that_may_come_back_is_an_outage(self):
        for code in (408, 429, 500, 503):
            with self.subTest(code=code), self.assertRaises(urllib.error.HTTPError):
                self.check(sig=None, code=code)
        self.check()

    def test_an_image_over_the_limit_is_refused(self):
        with mock.patch.object(pk.module("upstream"), "IMAGE_MAX", 100), mock.patch.object(pk, "CHUNK", 64), \
                self.assertRaisesRegex(pk.Unverified, "over 100 bytes"):
            self.check()

    def test_the_keyring_must_be_the_pinned_key_before_anything_is_fetched(self):
        self.p = dataclasses.replace(self.p, keyring=pk.BUILTIN["almalinux-10-genericcloud"].keyring)
        with self.assertRaisesRegex(pk.Unverified, "not the pinned D2EB4462"):
            self.check()
        self.assertEqual(self.fetches, [])


class CacheSignedImage(unittest.TestCase):
    """parents.cache_parent with a parent signed over its image: verify_signed_image before the node's download-url;
    refused, nothing downloaded; unreachable, a RuntimeError (the next apply tries again), never an OSError."""

    def setUp(self):
        from stubpve import Stub
        self.stub = Stub.for_test(self, kind="cluster", state={"nodes": {"node1": "online"}, "files": {}})
        self.stub.activate(self)
        self.stub.in_process(self, pk)
        self.src = dict(bakery.SOURCES[VM])

    def cache(self, verify):
        bakery.patch(self, "verify_signed_image", verify, module="upstream")
        return pk.cache_parent(VM, self.src, "node1", 300, freed=100)

    def test_checked_then_downloaded(self):
        seen = []
        self.assertEqual(self.cache(lambda p, src, timeout, workdir: seen.append((p.name, src, workdir))),
                         "downloaded")
        self.assertEqual(seen, [(VM, self.src, pk.LIB)])
        self.assertIn(f"--filename {self.src['file']} --url {self.src['url']} --checksum {self.src['sha512']} "
                      "--checksum-algorithm sha512", self.stub.calls())

    def test_refused_downloads_nothing(self):
        def bad(*a):
            raise pk.Unverified("parent alpine-3.25-cloudinit: x.asc doesn't verify x")
        with self.assertRaises(pk.Unverified):
            self.cache(bad)
        self.assertNotIn("download-url", self.stub.calls())

    def test_unreachable_is_a_runtime_error(self):
        for e in (urllib.error.URLError("no route"), TimeoutError("slow"), FileNotFoundError("no LIB")):
            def down(*a, e=e):
                raise e
            with self.subTest(e=type(e).__name__), self.assertRaisesRegex(RuntimeError, "couldn't be fetched"):
                self.cache(down)
        self.assertNotIn("download-url", self.stub.calls())


class Scan(unittest.TestCase):
    def parse(self, out=SCAN_OUT, pages=None):
        pages = secdb_pages() if pages is None else pages

        def fetch(u):
            if u not in pages:
                raise urllib.error.URLError(f"{u}: unreachable")
            return pages[u]
        with mock.patch.object(pk, "secdb_fetch", fetch):
            return pk.parse_apk_scan(out)

    def test_the_templates_packages_against_its_secdb(self):
        """alpine-3.24-default_20261105's packages against 3.24's secdb (trimmed): busybox 1.37.0-r31 and its
        subpackages lack r32, r33 and r34 (3 CVEs); libcrypto3 and libssl3, openssl's, at 3.5.9-r0 lack 3.5.9-r1 (5),
        -r2 (2) and 3.5.10-r0 (5: 10 after 9 in apk's order, not a string's); zlib 1.3.2-r1 lacks 1.4-r0 (1); musl
        is at its newest fix; apk-tools is past 2.12's; bridge and the rest have only "0" (no fix). 16 distinct CVEs,
        severity unknown."""
        self.assertEqual(self.parse(), {"fixable": 16, "high": None, "remote": None})

    def test_ids_are_tokenised_and_a_zero_is_no_fix(self):
        """Compound ids count each CVE in them once; GHSA, XSA, ALPINE- and "CVE pending" ids count nothing; a
        "0" key lists CVEs that never applied; a version apk wouldn't take is skipped; a package past a fix, or of
        an origin secdb doesn't list, lacks nothing; a binary package is matched by its origin, not its name."""
        import json
        db = {"distroversion": "v3.24", "reponame": "main", "urlprefix": "x", "apkurl": "x", "archs": ["x86_64"],
              "packages": [{"pkg": {"name": "foo", "secfixes": {
                  "1.2-r1": ["CVE-2026-1001 / GHSA-abcd-efgh-ijkl", "XSA-480", "CVE-2016-10013 XSA-204"],
                  "1.2-r2": ["ALPINE-13661", "CVE pending (upstream)", "CVE-2026-1001"],
                  "1.1-r0": ["CVE-2025-9"], "0": ["CVE-2020-7"], "not a version": ["CVE-2026-5"]}}},
                  {"pkg": {"name": "bar", "secfixes": {"2.0-r0": ["CVE-2026-2002"]}}}]}
        pages = {"https://secdb.alpinelinux.org/v3.24/main.json": json.dumps(db).encode(),
                 "https://secdb.alpinelinux.org/v3.24/community.json":
                     json.dumps(dict(db, reponame="community", packages=[])).encode()}
        pkgs = ["libfoo 1.2-r0 foo", "bar 2.0-r0 bar", "other 0.1-r0 other"] + [f"p{i} 1-r0 p{i}" for i in range(9)]
        out = "alpine 3.24.4\n" + "".join(x + "\n" for x in pkgs) + f"end {len(pkgs)}\n"
        self.assertEqual(self.parse(out, pages), {"fixable": 2, "high": None, "remote": None},
                         "CVE-2026-1001 and CVE-2016-10013")

    def test_output_it_cant_read_is_refused_never_zero(self):
        lines = SCAN_OUT.splitlines()
        body = lines[1:-1]
        for out, msg in (("", "no apk package list"),
                         ("\n".join(["alpine edge"] + lines[1:]), "not an apk package list"),
                         ("\n".join(lines[:-1]), "not an apk package list"),
                         ("\n".join(lines[:-1] + ["end 99"]), "says 99 packages, and has 34"),
                         ("\n".join(lines[:1] + body[:3] + ["end 3"]), "only 3 packages"),
                         ("\n".join(lines[:1] + body[:-1] + ["musl 1.2.6-r3", lines[-1]]), "not an installed package"),
                         ("\n".join(lines[:1] + body[:-1] + ["zlib not-a-version zlib", lines[-1]]),
                          "not an installed package")):
            with self.subTest(msg=msg), self.assertRaisesRegex(ValueError, msg):
                self.parse(out)

    def test_another_releases_secdb_is_refused(self):
        pages = secdb_pages()
        url = "https://secdb.alpinelinux.org/v3.24/main.json"
        pages[url] = pages[url].replace(b'"v3.24"', b'"v3.25"')
        with self.assertRaisesRegex(ValueError, "holds v3.25 main's fixes"):
            self.parse(pages=pages)
        with self.assertRaisesRegex(pk.ScanSourceDown, r"v3\.25/main\.json unreadable"):   # the image's release's
            self.parse(SCAN_OUT.replace("alpine 3.24.4", "alpine 3.25.1"), pages={})

    def test_secdb_unreachable_is_recorded_as_a_scan_that_didnt_run(self):
        class Inst:
            cut = ()

            def exec(self, script, timeout, step):
                return 0, SCAN_OUT, ""

        class Log:
            lines = []

            def line(self, x):
                self.lines.append(x)

            def step(self, *a):
                pass
        with mock.patch.object(pk, "secdb_fetch", mock.Mock(side_effect=urllib.error.URLError("down"))):
            got = pk.cve_scan(Inst(), CT, Log())
        self.assertEqual(got["unknown"], "failed")
        self.assertEqual(got["scanner"], "apk installed database, Alpine secdb")
        self.assertIn("v3.24/main.json unreadable", got["error"])
        with mock.patch.object(pk, "secdb_fetch", lambda u: secdb_pages()[u]):
            got = pk.cve_scan(Inst(), CT, Log())
        self.assertEqual(got, {"fixable": 16, "high": None, "remote": None,
                               "scanner": "apk installed database, Alpine secdb"})
        self.assertIn("test-cve-scan: 16 with a fix (severity unknown)", Log.lines)
        self.assertEqual(pk.cve_text(got), "16 CVEs with a fix (severity unknown)")

    def test_the_scan_script_reads_apks_installed_database(self):
        """Under bash with a fake root: every package's name, version and origin (its own name with none), in the
        database's order, the release first and the count last; a missing database fails the scan."""
        installed = ("C:Q1a=\nP:libcrypto3\nV:3.5.9-r0\nA:x86_64\no:openssl\nF:usr/lib\n\n"
                     "C:Q1b=\nP:musl\nV:1.2.6-r3\nF:lib\nR:libc.so\n\nP:zlib\nV:1.3.2-r1\no:zlib\n")
        with tempfile.TemporaryDirectory() as d:
            db, rel = os.path.join(d, "installed"), os.path.join(d, "alpine-release")
            with open(db, "w", encoding="utf-8") as f:
                f.write(installed)
            with open(rel, "w", encoding="utf-8") as f:
                f.write("3.24.4\n")
            script = pk.APK_SCAN.replace("/lib/apk/db/installed", db).replace("/etc/alpine-release", rel)
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual((r.returncode, r.stdout), (0, "alpine 3.24.4\nlibcrypto3 3.5.9-r0 openssl\n"
                                                           "musl 1.2.6-r3 musl\nzlib 1.3.2-r1 zlib\nend 3\n"), r.stderr)
            r = subprocess.run(["bash", "-c", script.replace(db, db + "-gone")], capture_output=True, text=True,
                               timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("end", r.stdout)


if __name__ == "__main__":
    unittest.main()
