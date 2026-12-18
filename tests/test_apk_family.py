"""The apk family (Alpine: apk-tools, OpenRC, BusyBox; integrity.FAMILIES["apk"]): apk's version order, Alpine's
secdb read as a security index (each origin's fix given to its binary packages), the seen check, the package list
and owned check read from apk's installed database, the no-updates step and test hold, the bootstrap that puts bash
in a build instance, the kernel check, and the family's wiring; the scripts run under bash (sh for the bootstrap) with
fake tools, never on Alpine itself."""
import base64
import dataclasses
import gzip
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from bakery import pk

SECDB = "https://secdb.alpinelinux.org/v3.25/main.json"
APKINDEX = "https://dl-cdn.alpinelinux.org/alpine/v3.25/main/x86_64/APKINDEX.tar.gz"


def secdb(packages, release="v3.25", repo="main"):
    """A secdb file's bytes, in the shape https://secdb.alpinelinux.org/v3.25/main.json has (checked 2026-12-17)."""
    return json.dumps({"apkurl": "{{urlprefix}}/{{distroversion}}/{{reponame}}/{{arch}}/{{pkg.name}}-{{pkg.ver}}.apk",
                       "archs": ["x86_64"], "reponame": repo, "urlprefix": "https://dl-cdn.alpinelinux.org/alpine",
                       "distroversion": release,
                       "packages": [{"pkg": {"name": n, "secfixes": f}} for n, f in packages.items()]}).encode()


TEST_KEY = "test@example.org-0000.rsa.pub"   # the name the test key is pinned under (APK_KEYS) and signs as


def der(tag, body):
    """One DER element: <tag>, its length, <body>."""
    n = len(body)
    return bytes([tag]) + (bytes([n]) if n < 128 else bytes([0x80 | 2]) + n.to_bytes(2, "big")) + body


def der_int(v):
    return der(0x02, v.to_bytes(v.bit_length() // 8 + 1, "big"))


def prime(bits):
    """A random probable prime of <bits> bits (Miller-Rabin, 40 rounds)."""
    while True:
        p = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if any(p % q == 0 for q in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61, 67, 71, 73)):
            continue
        d, r = p - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(40):
            x = pow(secrets.randbelow(p - 3) + 2, d, p)
            if x in (1, p - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, p)
                if x == p - 1:
                    break
            else:
                break
        else:
            return p


def rsa_key():
    """A 2048-bit RSA key made for the test run, never committed: ((n, e, d), its public half's DER
    SubjectPublicKeyInfo, as an .rsa.pub's PEM body decodes to)."""
    e = 65537
    while True:
        p, q = prime(1024), prime(1024)
        phi = (p - 1) * (q - 1)
        if p != q and (p * q).bit_length() == 2048 and phi % e:
            break
    n = p * q
    spki = der(0x30, der(0x30, pk.RSA_ALGORITHM) + der(0x03, b"\x00" + der(0x30, der_int(n) + der_int(e))))
    return (n, e, pow(e, -1, phi)), spki


KEY, KEY_DER = rsa_key()
OTHER, _ = rsa_key()


def rsa_sign(key, digest, data):
    """An RSA PKCS#1 v1.5 signature by <key> ((n, e, d)) over <data> with <digest>."""
    n, _, d = key
    k = (n.bit_length() + 7) // 8
    t = pk.DIGEST_INFO[digest] + hashlib.new(digest, data).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def tar(files, end):
    """A tar of <files> ((name, bytes)); with no end-of-archive blocks unless <end>, as abuild-sign writes its
    signatures' tar (its members' headers and data only)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name, data in files:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    return raw if end else raw[:sum(512 * (1 + -(-len(data) // 512)) for _, data in files)]


def signed(body, sigs=None):
    """<body> (an index's gzip member) after a signatures' gzip member, as Alpine's mirror serves an APKINDEX.tar.gz.
    <sigs>: the signatures, each (member name, key or None for one that isn't a signature, digest) over <body>; one
    by the test key, RSA (SHA-1, as Alpine signs), by default."""
    if sigs is None:
        sigs = [(f".SIGN.RSA.{TEST_KEY}", KEY, "sha1")]
    files = [(name, rsa_sign(key, digest, body) if key else b"x") for name, key, digest in sigs]
    return gzip.compress(tar(files, end=False)) + body


def index_member(records):
    """An APKINDEX.tar.gz's index member, gzipped: a tar of DESCRIPTION and APKINDEX. <records>: (name, version, origin
    or None)."""
    text = "".join(f"C:Q1x=\nP:{n}\nV:{v}\nA:x86_64\n" + (f"o:{o}\n" if o else "") + "\n" for n, v, o in records)
    return gzip.compress(tar([("DESCRIPTION", b"v3.25"), ("APKINDEX", text.encode())], end=True))


def apkindex(records, sigs=None):
    """An APKINDEX.tar.gz's bytes: index_member(<records>), signed() with <sigs>."""
    return signed(index_member(records), sigs)


class PinnedTestKey(unittest.TestCase):
    """The test key pinned as Alpine's only key (APK_KEYS) for each test, its DER in a temporary file."""
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "test.der")
        with open(path, "wb") as f:
            f.write(KEY_DER)
        p = mock.patch.object(pk, "APK_KEYS", {TEST_KEY: (path, hashlib.sha256(KEY_DER).hexdigest())})
        p.start()
        self.addCleanup(p.stop)


def fakebin(d, tools):
    """<tools> ({name: sh body}) as executables in <d>/fakebin; that directory."""
    b = os.path.join(d, "fakebin")
    os.makedirs(b, exist_ok=True)
    for name, body in tools.items():
        with open(os.path.join(b, name), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(os.path.join(b, name), 0o755)
    return b


class VersionOrder(unittest.TestCase):
    def test_apk_version_order(self):
        """apk_cmp as apk orders versions (apk-tools 3.0.12's version.c, cases from its test/unit/version.data):
        numbers as numbers (as strings after a leading zero), a letter after them, the suffixes' own order with no
        suffix between rc and cvs, a commit hash, the revision; the longer of two otherwise equal is newer unless
        what it has next is a pre-release suffix."""
        for a, b, want in (
                ("1.0", "1.0", 0), ("2.34", "0.1.0_alpha", 1), ("1.0.4-r3", "1.0.4-r4", -1),
                ("1.0.4-r10", "1.0.4-r9", 1),
                ("1.6", "1.0.2", 1), ("1.1", "1.1_alpha1", 1), ("1.2.1", "1.2", 1), ("1.2", "1.3_alpha", -1),
                ("0.1.0_alpha2", "0.1.0_alpha", 1), ("1.0_alpha", "1.0_beta", -1), ("1.0_beta", "1.0_pre", -1),
                ("1.0_pre", "1.0_rc", -1), ("1.0_rc1", "1.0", -1), ("1.0", "1.0_cvs", -1), ("1.0_cvs", "1.0_svn", -1),
                ("1.0_git", "1.0_hg", -1), ("1.0_hg", "1.0_p", -1), ("1.0_p1", "1.0", 1), ("9.9_p2-r0", "9.9_p1-r5", 1),
                ("1.0a", "1.0", 1), ("1.0b", "1.0a", 1), ("1.0a", "1.0.1", -1), ("1.01", "1.1", -1), ("1.10", "1.9", 1),
                ("1.0-r0", "1.0", 1), ("1.0~abc", "1.0~abd", -1), ("1.0~abc-r1", "1.0~abc-r0", 1),
                ("3.5.10-r0", "3.5.9-r2", 1), ("1.37.0-r34", "1.37.0-r4", 1), ("6.12.58-r0", "6.12.58-r0", 0)):
            with self.subTest(a=a, b=b):
                self.assertEqual(pk.apk_cmp(a, b), want)
                self.assertEqual(pk.apk_cmp(b, a), -want)
        for bad in ("", "a1", "1.0bc", "0.1a1", "0.1_foobar", "0.1-r", "0.1-r2-r3", "0.1-pre1", "1.0_pre2~",
                    "1.0-r2_p3", "1.0.", "1.0 ", "1.A", "1." + "9" * 20):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pk.apk_cmp(bad, "1.0-r0")
        self.assertEqual(pk.apk_vercmp("1.0", "1.0bc"), -1, "an invalid one still ordered, as apk does")
        self.assertTrue(pk.apk_valid("0.1_pre2~1234abcd-r1"))
        self.assertIs(pk.FAMILIES["apk"].cmp, pk.apk_cmp)


class SecurityIndex(PinnedTestKey):
    def test_secdb_newest_fix_of_each_origin(self):
        """parse_secdb: each origin's newest fixed version in apk's order, never "0" (CVEs that never applied to the
        release), a version apk wouldn't take skipped with a line; a file of another shape refused."""
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            release, repo, fixes = pk.parse_secdb(secdb({
                "openssl": {"0": ["CVE-2022-1292"], "3.5.9-r0": ["CVE-2026-1"], "3.5.10-r0": ["CVE-2026-2"]},
                "busybox": {"1.37.0-r4": ["CVE-2025-1"], "1.37.0-r34": ["CVE-2026-3 / GHSA-x"]},
                "odd": {"x1": ["CVE-2026-4"]}, "never": {"0": ["CVE-2020-5"]}}), "alpine-security")
        self.assertEqual((release, repo), ("v3.25", "main"))
        self.assertEqual(fixes, {"openssl": "3.5.10-r0", "busybox": "1.37.0-r34"})
        self.assertIn("alpine-security: odd 'x1' isn't an apk version; skipped", err.getvalue())
        for bad in (b"[", b"[]", json.dumps({"packages": [], "reponame": "main"}).encode(),
                    secdb({}).replace(b'"packages": []', b'"packages": [{"pkg": "x"}]')):
            with self.subTest(bad=bad[:40]), self.assertRaises(ValueError):
                pk.parse_secdb(bad)

    def test_apk_index_gives_each_binary_its_origins_fix(self):
        """apk_index: the secdb file's fixes, by origin, given to every binary package the same release's and
        repository's APKINDEX names with that origin (libcrypto3 and libssl3 have openssl's), read from Alpine's
        mirror at the release and repository the secdb url names; a url that isn't a secdb file's, or a file for
        another release or repository, refused before anything is fetched."""
        index = apkindex([("openssl", "3.5.9-r0", "openssl"), ("libcrypto3", "3.5.9-r0", "openssl"),
                          ("libssl3", "3.5.9-r0", "openssl"), ("busybox", "1.37.0-r30", "busybox"),
                          ("busybox-binsh", "1.37.0-r30", "busybox"), ("zlib", "1.3.1-r2", None)])
        opened = []

        def urlopen(req, timeout):
            opened.append(req.full_url)
            return io.BytesIO(index)
        fixes = secdb({"openssl": {"3.5.10-r0": ["CVE-2026-2"]}, "zlib": {"1.3.1-r3": ["CVE-2026-9"]},
                       "gone": {"1.0-r1": ["CVE-2026-8"]}})
        with mock.patch("urllib.request.urlopen", urlopen):
            got = pk.apk_index(fixes, "alpine-security", SECDB)
            self.assertEqual(opened, [APKINDEX])
            self.assertEqual(got, {"openssl": "3.5.10-r0", "libcrypto3": "3.5.10-r0", "libssl3": "3.5.10-r0",
                                   "zlib": "1.3.1-r3"})
            for url, data in (("https://example.com/v3.25/main.json", fixes),
                              (SECDB, secdb({}, release="v3.24")), (SECDB, secdb({}, repo="community")),
                              ("https://secdb.alpinelinux.org/v3.25/../main.json", fixes)):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    pk.apk_index(data, "alpine-security", url)
            self.assertEqual(len(opened), 1, "nothing fetched for a refused one")
        self.assertIs(pk.FAMILIES["apk"].parse_index, pk.apk_index)

    def test_apkindex_whole_or_refused(self):
        """parse_apkindex: both gzip members read, a package with no origin its own; a cut stream, one over
        APKINDEX_MAX, or an archive without an APKINDEX refused, each signed."""
        data = apkindex([("musl", "1.2.6-r3", "musl"), ("zlib", "1.3.1-r2", None)])
        self.assertEqual(pk.parse_apkindex(data), {"musl": "musl", "zlib": "zlib"})
        body = pk.apkindex_signed(data)
        with self.assertRaisesRegex(ValueError, "cut short|not a whole"):
            pk.parse_apkindex(signed(body[:-20]))
        with mock.patch.object(pk, "APKINDEX_MAX", 100), self.assertRaisesRegex(ValueError, "over 100 bytes"):
            pk.parse_apkindex(data)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            t.addfile(tarfile.TarInfo("DESCRIPTION"), io.BytesIO(b""))
        with self.assertRaisesRegex(ValueError, "no APKINDEX"):
            pk.parse_apkindex(signed(gzip.compress(buf.getvalue())))

    def test_apkindex_signature_checked_first(self):
        """apkindex_signed, as apk checks an index: the index's member as served, after the signatures' member, is
        what's returned and read once the first signature by a pinned key verifies over it (RSA SHA-1, RSA256 and
        RSA512 alike, an unpinned key's or an unknown type's skipped before it); a tampered index, a signature by
        another key under the pinned key's name, no signature by a pinned key, no signatures' member at all, a member
        there that isn't a signature, or nothing after it refused, and parse_apkindex and apk_index read nothing of
        a refused one."""
        records = [("musl", "1.2.6-r3", "musl")]
        body = index_member(records)
        data = signed(body)
        self.assertEqual(pk.apkindex_signed(data), body)
        for kind, digest in (("RSA256", "sha256"), ("RSA512", "sha512")):
            with self.subTest(kind=kind):
                self.assertEqual(pk.parse_apkindex(apkindex(records, [(f".SIGN.{kind}.{TEST_KEY}", KEY, digest)])),
                                 {"musl": "musl"})
        skipped = [(".SIGN.RSA.other@example.org-1111.rsa.pub", OTHER, "sha1"),
                   (f".SIGN.DSA.{TEST_KEY}", None, "sha1"), (f".SIGN.RSA.{TEST_KEY}", KEY, "sha1")]
        self.assertEqual(pk.parse_apkindex(apkindex(records, skipped)), {"musl": "musl"})
        tampered = bytearray(data)
        tampered[-30] ^= 1
        refused = (
            ("tampered", bytes(tampered), "signature by test@example.org-0000.rsa.pub doesn't verify"),
            ("another index", data[:-len(body)] + index_member([("evil", "1-r0", "musl")]), "doesn't verify"),
            ("another key", apkindex(records, [(f".SIGN.RSA.{TEST_KEY}", OTHER, "sha1")]), "doesn't verify"),
            ("wrong digest", apkindex(records, [(f".SIGN.RSA256.{TEST_KEY}", KEY, "sha1")]), "doesn't verify"),
            ("unknown key", apkindex(records, [(".SIGN.RSA.other@example.org-1111.rsa.pub", OTHER, "sha1")]),
             r"no RSA signature by a pinned Alpine key \(signatures: \.SIGN\.RSA\.other@"),
            ("unpinned type", apkindex(records, [(f".SIGN.DSA.{TEST_KEY}", None, "sha1")]), "no RSA signature"),
            ("no signature", apkindex(records, []), r"no RSA signature by a pinned Alpine key \(signatures: none\)"),
            ("no signatures' member", body, "nothing after its signatures"),
            ("not a signature", apkindex(records, [("DESCRIPTION", None, "sha1")]), "holds 'DESCRIPTION'"),
            ("nothing after it", data[:len(data) - len(body)], "nothing after its signatures"),
            # a compressed tar inside the signatures' member is refused, not decompressed unbounded (mode "r:")
            ("compressed signatures", gzip.compress(gzip.compress(
                tar([(f".SIGN.RSA.{TEST_KEY}", rsa_sign(KEY, "sha1", body))], end=False))) + body,
             "aren't a tar"),
            ("not gzip", b"not gzip", "aren't a whole gzip stream"))
        for what, bad, why in refused:
            with self.subTest(what=what):
                with self.assertRaisesRegex(ValueError, why):
                    pk.apkindex_signed(bad)
                with self.assertRaises(ValueError):
                    pk.parse_apkindex(bad)
        with mock.patch("urllib.request.urlopen", lambda req, timeout: io.BytesIO(bytes(tampered))), \
                self.assertRaisesRegex(ValueError, "doesn't verify"):
            pk.apk_index(secdb({"musl": {"1.2.6-r4": ["CVE-2026-1"]}}), "alpine-security", SECDB)

    def test_apk_keys_pinned(self):
        """apk_key: a pinned key's shipped file must hash to its pin (a missing or swapped one refused), and a name
        that isn't pinned is no key; rsa_public_key refuses DER that isn't one whole RSA SubjectPublicKeyInfo."""
        self.assertEqual(pk.apk_key(TEST_KEY)[1], 65537)
        self.assertIsNone(pk.apk_key("other@example.org-1111.rsa.pub"))
        path, pin = pk.APK_KEYS[TEST_KEY]
        with mock.patch.object(pk, "APK_KEYS", {TEST_KEY: (path, "0" * 64)}), \
                self.assertRaisesRegex(ValueError, "isn't the pinned key"):
            pk.apk_key(TEST_KEY)
        with mock.patch.object(pk, "APK_KEYS", {TEST_KEY: (path + ".gone", pin)}), \
                self.assertRaisesRegex(ValueError, "can't be read"):
            pk.apk_key(TEST_KEY)
        for bad in (b"", KEY_DER[:-1], KEY_DER + b"\x00", KEY_DER.replace(pk.RSA_ALGORITHM, bytes(13))):
            with self.subTest(bad=bad[:8]), self.assertRaises(ValueError):
                pk.rsa_public_key(bad)


class AlpineKeys(unittest.TestCase):
    def test_alpine_keys_shipped_as_pinned(self):
        """Alpine's own keys (APK_KEYS), as shipped in lib/pvebakery/keys/, match their pins and are RSA keys of 2048
        bits or more."""
        self.assertEqual(len(pk.APK_KEYS), 3)
        for name in pk.APK_KEYS:
            with self.subTest(name=name):
                self.assertTrue(name.startswith("alpine-devel@lists.alpinelinux.org-"))
                self.assertGreaterEqual(pk.apk_key(name)[0].bit_length(), 2048)

    def test_security_fixes_in_apks_order(self):
        """An apk image's manifest matched in apk's order: -r10 is newer than -r9, a _p release newer than none."""
        pkgs = ["libcrypto3 3.5.9-r9", "busybox 1.37.0-r34", "openssh 10.2_p1-r0"]
        index = {"libcrypto3": "3.5.9-r10", "busybox": "1.37.0-r4", "openssh": "10.2_p1-r0"}
        self.assertEqual(pk.security_fixes({"packages": pkgs}, index, family="apk"),
                         [("libcrypto3", "3.5.9-r9", "3.5.9-r10")])

    def test_apk_seen_reads_apk_policy(self):
        """apk_seen: one `apk policy` naming the packages whose fix the image lacks (never a name apk couldn't have,
        counted as tried instead), every version it lists under each name read; a fix it doesn't offer is said; apk
        failing is None."""
        lines = []
        log = pk.RunLog(lines.append)
        b = mock.Mock()
        b.exec.return_value = (0, "libcrypto3 policy:\n  3.5.9-r0:\n    lib/apk/db/installed\n"
                                  "    https://dl-cdn.alpinelinux.org/alpine/v3.25/main\n  3.5.10-r0:\n"
                                  "    https://dl-cdn.alpinelinux.org/alpine/v3.25/main\n"
                                  "libssl3 policy:\n  3.5.9-r0:\n    lib/apk/db/installed\n", "")
        pkgs = ["libcrypto3 3.5.9-r0", "libssl3 3.5.9-r0", "-x 1.0-r0", "zlib 1.3.1-r3"]
        index = {"libcrypto3": "3.5.10-r0", "libssl3": "3.5.10-r0", "-x": "2.0-r0", "zlib": "1.3.1-r3"}
        with mock.patch.object(pk, "stdout_cut", lambda inst: False):
            seen = pk.apk_seen(b, pkgs, index, log)
            self.assertEqual(b.exec.call_args[0][0], "set -e\napk policy libcrypto3 libssl3\n")
            self.assertEqual(seen, {"-x": {"2.0-r0"}, "libcrypto3": {"3.5.9-r0", "3.5.10-r0"},
                                    "libssl3": {"3.5.9-r0"}})
            self.assertTrue(any("apk here doesn't offer libssl3 3.5.10-r0 yet" in x for x in lines), lines)
            self.assertEqual(pk.security_tried(pkgs, index, None, seen, "apk"),
                             {"libcrypto3": "3.5.10-r0", "-x": "2.0-r0"})
            b.exec.return_value = (1, "", "ERROR: unable to lock database")
            self.assertIsNone(pk.apk_seen(b, pkgs, index, log))
            self.assertIsNone(pk.apk_seen(b, pkgs, None, log), "no index: nothing asked")
        self.assertIs(pk.FAMILIES["apk"].seen, pk.apk_seen)


INSTALLED = """C:Q1abc=
P:alpine-baselayout
V:3.7.1-r8
A:x86_64
o:alpine-baselayout
F:etc
R:hosts
F:etc/apk
F:etc/conf.d

C:Q1def=
P:busybox
V:1.37.0-r34
o:busybox
F:bin
R:busybox
F:etc/udhcpc
R:udhcpc.conf

C:Q1ghi=
P:musl
V:1.2.6-r3
R:no-folder-before
F:lib
R:ld-musl-x86_64.so.1
"""


class Scripts(unittest.TestCase):
    def run_bash(self, script, env, shell="bash"):
        r = subprocess.run([shutil.which(shell), "-c", script], capture_output=True, text=True, timeout=30, env=env)
        return r.returncode, r.stdout, r.stderr

    def test_the_package_list_and_owned_check_read_apks_database(self):
        """APK_PACKAGE_LIST from an installed database: "name version" lines, sorted; a missing database fails the
        step. OWNED_CHECK_APK: a package owning the directory (an F: line) or anything under it (an R: file in a
        directory under it) is exit 5 with "<pkg>: <path>" (a path that only starts with the same letters isn't);
        no database is 4, no apk 3; unowned, it's made 0755, or set 0755 from 2755."""
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "installed")
            with open(db, "w", encoding="utf-8") as f:
                f.write(INSTALLED)
            env = dict(os.environ, PATH=fakebin(d, {"apk": "exit 0\n"}) + os.pathsep + os.environ["PATH"])
            script = pk.APK_PACKAGE_LIST.replace("/lib/apk/db/installed", db)
            self.assertEqual(self.run_bash(script, env)[:2],
                             (0, "alpine-baselayout 3.7.1-r8\nbusybox 1.37.0-r34\nmusl 1.2.6-r3\n"))
            self.assertNotEqual(self.run_bash(script.replace(db, db + "-gone"), env)[0], 0, "pipefail")

            cfg = os.path.join(d, "etc-app")

            def owned(text=None, gone=False):
                with open(db, "w", encoding="utf-8") as f:
                    f.write(INSTALLED + (text or "").replace("@CFG@", cfg.lstrip("/")))
                script = pk.OWNED_CHECK_APK.replace("@DIR@", cfg).replace("chown 0:0 ", "true ")
                return self.run_bash(script.replace("/lib/apk/db/installed", db + ("-gone" if gone else "")), env)[:2]
            self.assertEqual(owned(), (0, ""))
            self.assertEqual(os.stat(cfg).st_mode & 0o7777, 0o755)
            os.chmod(cfg, 0o2755)
            self.assertEqual(owned(), (0, ""))
            self.assertEqual(os.stat(cfg).st_mode & 0o7777, 0o755, "a component's g+s cleared")
            os.rmdir(cfg)
            self.assertEqual(owned("\nP:other\nV:1-r0\nF:@CFG@-not\nR:x\n"), (0, ""), "only the same letters")
            os.rmdir(cfg)
            self.assertEqual(owned("\nP:tools\nV:1-r0\nF:@CFG@/secrets\nR:k\n"),
                             (5, f"tools: {cfg}/secrets\ntools: {cfg}/secrets/k\n"))
            self.assertEqual(owned("\nP:tools\nV:1-r0\nF:@CFG@\n"), (5, f"tools: {cfg}\n"))
            self.assertFalse(os.path.lexists(cfg), "owned: nothing made")
            self.assertEqual(owned(gone=True)[0], 4, "no database: can't tell")
            r = subprocess.run([shutil.which("bash"), "-c", pk.OWNED_CHECK_APK.replace("@DIR@", cfg)],
                               capture_output=True, text=True, timeout=30, env=dict(env, PATH=d))
            self.assertEqual(r.returncode, 3, r.stderr)

    def test_no_updates_removes_apk_cron_only_where_installed(self):
        """NO_UPDATES_APK: apk-cron (the daily `apk upgrade`) removed when installed, nothing asked to remove when
        it isn't; what the apk family's no-updates step is."""
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "apk.log")
            env = dict(os.environ, PATH=fakebin(d, {"apk": f'echo "apk $*" >> {log}\n'
                                                           '[ "$1 $2" != "info -e" ] || exit "$FAKE_MISSING"\n'})
                       + os.pathsep + os.environ["PATH"])
            for missing, want in ((0, "apk info -e apk-cron\napk --wait 600 del apk-cron\n"),
                                  (1, "apk info -e apk-cron\n")):
                if os.path.exists(log):
                    os.remove(log)
                self.assertEqual(self.run_bash(pk.NO_UPDATES_APK, dict(env, FAKE_MISSING=str(missing)))[0], 0)
                with open(log, encoding="utf-8") as f:
                    self.assertEqual(f.read(), want)
        self.assertEqual(pk.FAMILIES["apk"].no_updates, pk.NO_UPDATES_APK)

    def test_the_test_hold_makes_the_periodic_job_not_executable_and_waits(self):
        """TEST_HOLD_APK: each periodic job named apk made not executable (run-parts skips it), others left; an apk
        run going waited for; one that never ends fails after 15 minutes."""
        with tempfile.TemporaryDirectory() as d:
            periodic = os.path.join(d, "periodic")
            for job in ("daily/apk", "daily/other", "weekly/apk"):
                os.makedirs(os.path.dirname(os.path.join(periodic, job)), exist_ok=True)
                with open(os.path.join(periodic, job), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(os.path.join(periodic, job), 0o755)
            count = os.path.join(d, "busy")
            bindir = fakebin(d, {"pidof": f'n=$(cat {count}); [ "$n" = forever ] && exit 0\n'
                                          f'[ "$n" -gt 0 ] || exit 1\necho $((n - 1)) > {count}\nexit 0\n',
                                 "sleep": "exit 0\n"})
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
            script = pk.TEST_HOLD_APK.replace("/etc/periodic", periodic)
            with open(count, "w", encoding="utf-8") as f:
                f.write("2")
            code, out, err = self.run_bash(script, env)
            self.assertEqual(code, 0, err)
            self.assertIn("waiting for apk's own run to finish", out)
            self.assertIn("apk's periodic job held in the test instance", out)
            def mode(job):
                return os.stat(os.path.join(periodic, job)).st_mode & 0o777
            self.assertEqual((mode("daily/apk"), mode("weekly/apk"), mode("daily/other")), (0o644, 0o644, 0o755))
            with open(count, "w", encoding="utf-8") as f:
                f.write("forever")
            code, out, err = self.run_bash(script, env)
            self.assertEqual(code, 1)
            self.assertIn("apk's own run still going after 15 minutes", err)
            os.chmod(os.path.join(periodic, "daily/apk"), 0o755)
            fakebin(d, {"chmod": "exit 1\n"})
            with open(count, "w", encoding="utf-8") as f:
                f.write("0")
            code, out, err = self.run_bash(script, env)
            self.assertEqual(code, 1, "a job left executable fails the hold")
            self.assertIn(f"couldn't hold {periodic}/daily/apk: still executable, so run-parts would run it", err)
            self.assertNotIn("held in the test instance", out)

    def test_the_bootstrap_installs_bash_under_sh_once_theres_a_route(self):
        """APK_BOOTSTRAP, under sh: nothing when bash is there; otherwise a default route waited for (BusyBox's ip
        output, the whole table), then `apk add bash`; no route after 300 s fails without asking apk."""
        with tempfile.TemporaryDirectory() as d:
            log, routes = os.path.join(d, "apk.log"), os.path.join(d, "routes")
            bindir = fakebin(d, {"apk": f'echo "apk $*" >> {log}\n',
                                 "ip": f'n=$(cat {routes}); echo "192.0.2.0/24 dev eth0 scope link"\n'
                                       f'if [ "$n" = never ]; then exit 0; fi\n'
                                       f'if [ "$n" -gt 0 ]; then echo $((n - 1)) > {routes}; exit 0; fi\n'
                                       'echo "default via 192.0.2.1 dev eth0"\n',
                                 "sleep": "exit 0\n"})
            env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])
            self.assertEqual(self.run_bash(pk.APK_BOOTSTRAP, env, "sh")[0], 0)
            self.assertFalse(os.path.exists(log), "bash is there: apk not asked")
            script = pk.APK_BOOTSTRAP.replace("command -v bash", "command -v no-such-bash")
            with open(routes, "w", encoding="utf-8") as f:
                f.write("3")
            code, out, err = self.run_bash(script, env, "sh")
            self.assertEqual(code, 0, err)
            with open(log, encoding="utf-8") as f:
                self.assertEqual(f.read(), "apk --wait 600 add bash\n")
            os.remove(log)
            with open(routes, "w", encoding="utf-8") as f:
                f.write("never")
            code, out, err = self.run_bash(script, env, "sh")
            self.assertEqual(code, 1)
            self.assertIn("no default route after 300 s", err)
            self.assertFalse(os.path.exists(log))

    def test_the_kernel_check_reads_the_running_kernels_modules(self):
        """KERNEL_BOOTS_APK: 0 while the running kernel's modules are there, 10 (restart) once the upgrade has
        replaced them."""
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, PATH=fakebin(d, {"uname": "echo 6.12.58-0-virt\n"}) + os.pathsep
                       + os.environ["PATH"])
            script = pk.KERNEL_BOOTS_APK.replace("/lib/modules", os.path.join(d, "modules"))
            os.makedirs(os.path.join(d, "modules", "6.12.58-0-virt"))
            self.assertEqual(self.run_bash(script, env)[0], 0)
            os.rmdir(os.path.join(d, "modules", "6.12.58-0-virt"))
            self.assertEqual(self.run_bash(script, env)[0], 10)

    def test_the_agent_is_started_by_the_init_system_there(self):
        """USER_DATA's runcmd (AGENT_ON): systemd's enable --now where systemctl is; else OpenRC's rc-update and
        rc-service (Alpine)."""
        self.assertIn(f'  - [sh, -c, "{pk.AGENT_ON}"]\n', pk.USER_DATA)
        self.assertNotIn('"', pk.AGENT_ON, "it sits in a YAML double-quoted string")
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "init.log")
            tools = {n: f'echo "{n} $*" >> {log}\n' for n in ("systemctl", "rc-update", "rc-service")}
            systemd = fakebin(os.path.join(d, "systemd"), {"systemctl": tools["systemctl"]})
            openrc = fakebin(os.path.join(d, "openrc"), {k: v for k, v in tools.items() if k != "systemctl"})
            for path, want in ((systemd, "systemctl enable --now qemu-guest-agent\n"),
                               (openrc, "rc-update add qemu-guest-agent default\nrc-service qemu-guest-agent start\n")):
                if os.path.exists(log):
                    os.remove(log)
                env = dict(os.environ, PATH=path)   # sh's own builtins and the fakes only: no real systemctl
                self.assertEqual(self.run_bash(pk.AGENT_ON, env, "sh")[0], 0)
                with open(log, encoding="utf-8") as f:
                    self.assertEqual(f.read(), want)


class BaselineScript(unittest.TestCase):
    """integrity.baseline_script() run under bash with BASELINE_PATHS pointed at temporary directories: generic, but
    here because an Alpine image is the one that lacks a path (Proxmox VE's container template has no /boot; the
    first real hello-ct-alpine build failed on it, 2026-12-17)."""

    def run_script(self, paths):
        with mock.patch.object(pk, "BASELINE_PATHS", paths):
            script = pk.baseline_script()
        return subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, timeout=30)

    def test_a_path_the_image_lacks_is_left_out(self):
        """Only the paths that exist are listed: a present path's files and entries are, a missing one's start point
        isn't (find would fail on it), and the step succeeds."""
        with tempfile.TemporaryDirectory() as d:
            etc, missing = os.path.join(d, "etc"), os.path.join(d, "boot")
            os.mkdir(etc)
            with open(os.path.join(etc, "a"), "w", encoding="utf-8") as f:
                f.write("x\n")
            r = self.run_script((etc, missing))
            self.assertEqual(r.returncode, 0, r.stderr)
            sums, meta = (gzip.decompress(base64.b64decode(line)) for line in r.stdout.splitlines())
            self.assertIn(os.path.join(etc, "a").encode(), sums)
            self.assertIn(etc.encode() + b"\0", meta)
            self.assertNotIn(missing.encode(), sums + meta)

    def test_no_path_at_all_fails_the_step(self):
        """None of the paths there: the step fails and says so, rather than find walking its default `.`."""
        with tempfile.TemporaryDirectory() as d:
            r = self.run_script((os.path.join(d, "usr"), os.path.join(d, "etc")))
            self.assertEqual(r.returncode, 1)
            self.assertIn(b"baseline: none of", r.stderr)
            self.assertEqual(r.stdout, b"")


class Wiring(unittest.TestCase):
    def test_the_apk_familys_profile(self):
        """FAMILIES["apk"]: Alpine's upgrade, seals, package list, owned check, no-updates step and test hold, the
        kernel check with no old-kernels step (apk keeps one kernel), and the bootstrap only it has; every script
        bash, the bootstrap sh (dash here: POSIX)."""
        apk = pk.FAMILIES["apk"]
        self.assertEqual((apk.upgrade, apk.kernel_boots, apk.old_kernels, apk.seal, apk.seal_lxc, apk.package_list,
                          apk.owned_check, apk.test_hold, apk.bootstrap),
                         (pk.UPGRADE_APK, pk.KERNEL_BOOTS_APK, "", pk.SEAL_APK, pk.SEAL_LXC_APK, pk.APK_PACKAGE_LIST,
                          pk.OWNED_CHECK_APK, pk.TEST_HOLD_APK, pk.APK_BOOTSTRAP))
        self.assertEqual((apk.upgrade_what, apk.owner_tool, apk.hold_what),
                         ("apk upgrade", "apk database", "apk's periodic job"))
        self.assertEqual((pk.FAMILIES["deb"].bootstrap, pk.FAMILIES["rpm"].bootstrap), ("", ""), "bash is there")
        self.assertIn("findutils", pk.UPGRADE_APK, "GNU find: the baseline's -printf")
        self.assertIn("-printf", pk.baseline_script())
        for shell, script in (("sh", pk.APK_BOOTSTRAP), ("sh", pk.AGENT_ON), ("bash", pk.SEAL_APK),
                              ("bash", pk.SEAL_LXC_APK), ("bash", pk.KERNEL_BOOTS_APK)):
            r = subprocess.run([shell, "-n"], input=script, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
        for script in (pk.APK_BOOTSTRAP, pk.UPGRADE_APK, pk.SEAL_APK, pk.SEAL_LXC_APK, pk.KERNEL_BOOTS_APK,
                       pk.OWNED_CHECK_APK, pk.APK_PACKAGE_LIST, pk.NO_UPDATES_APK, pk.TEST_HOLD_APK):
            self.assertTrue(script.isascii())
            self.assertNotIn("systemctl", script, "OpenRC: no systemd")
            self.assertNotIn("journalctl", script)

    def test_alpines_distribution_tables(self):
        """An Alpine parent (distro alpine, family apk): apk's no-updates step alone, ifupdown's network file skipped
        in a container, and in a VM what cloud-init and dhcpcd write at a first boot."""
        ct = pk.BUILTIN["debian-13-standard"]
        vm = pk.BUILTIN["debian-13-genericcloud"]
        alpine = {ct.name: dataclasses.replace(ct, family="apk", distro="alpine"),
                  vm.name: dataclasses.replace(vm, family="apk", distro="alpine")}
        with mock.patch.dict(pk.BUILTIN, alpine):
            self.assertEqual(pk.no_updates(ct.name, {}), pk.NO_UPDATES_APK)
            self.assertEqual(pk.no_updates(vm.name, {"keepAutoUpdates": True}), pk.KEEP_AUTO_UPDATES)
            self.assertIn("/etc/network/interfaces", pk.baseline_skip({"parent": ct.name}, False))
            self.assertEqual(pk.baseline_skip({"parent": vm.name}, True),
                             pk.BASELINE_SKIP + ("/etc/network/interfaces", "/etc/resolv.conf",
                                                 "/etc/udev/rules.d/70-persistent-net.rules"))
            self.assertIs(pk.family_of(ct.name), pk.FAMILIES["apk"])

    def test_an_alpine_vms_udev_net_rule_is_skipped_and_inittab_reported(self):
        """cloud-init's MAC-pinned 70-persistent-net.rules differs in every Alpine VM guest, so it's skipped, by its
        exact path: any other udev rule is still audited. /etc/inittab, whose serial getty line Alpine's initramfs
        rewrites at every boot, stays reported (https://github.com/sethkor/pvebakery/issues/173)."""
        skip = pk.BASELINE_SKIP + pk.BASELINE_SKIP_VM_DISTRO["alpine"]
        self.assertTrue(pk.match_skip("/etc/udev/rules.d/70-persistent-net.rules", skip))
        for audited in ("/etc/inittab", "/etc/udev/rules.d/99-x.rules", "/etc/udev/rules.d/70-persistent-net.rulesX",
                        "/etc/udev/udev.conf", "/lib/udev/rules.d/70-persistent-net.rules"):
            self.assertFalse(pk.match_skip(audited, skip), audited)
        self.assertFalse(any("udev" in p or "inittab" in p
                             for p in pk.BASELINE_SKIP_LXC_NET["alpine"] + pk.BASELINE_SKIP_LXC), "nor a container's")

    def test_alpines_own_directories_are_never_skipped(self):
        """guest.config_dir can't be one of Alpine's system directories in /etc (NEVER_SKIP)."""
        for d in ("/etc/apk", "/etc/conf.d", "/etc/crontabs", "/etc/local.d", "/etc/periodic", "/etc/runlevels"):
            self.assertIn(d, pk.NEVER_SKIP)


if __name__ == "__main__":
    unittest.main()
