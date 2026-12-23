"""tests/awstoe-validate.sh's download: the pinned version, latest/ once AWS drops that version, and what it refuses to
run (https://github.com/sethkor/pvebakery/issues/227).

The script runs from a temporary directory (its examples/ and tests/fixtures/ link to this checkout's) with SHA256 set
to the stub binary's, and with stub curl and gpg first on PATH: nothing is downloaded. The stub awstoe records that it
ran, accepts every document but awstoe-invalid.yml, and refuses that one for its missing action.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
AWSTOE = """#!/bin/sh
echo "$3" >>"$STUB_DIR/ran"
case $3 in *awstoe-invalid.yml) echo "missing action"; exit 1;; esac
"""
# <STUB_DIR>/s3.json: {"<file>?<pinned|latest>": [HTTP status, content]}; status 0: curl itself fails
CURL = f"#!{sys.executable}\n" + r"""
import json, os, sys
a = sys.argv[1:]
url = a[-1]
key = url.rsplit("/", 1)[1].split("?")[0] + ("?pinned" if "versionId=" in url else "?latest")
with open(os.path.join(os.environ["STUB_DIR"], "s3.json"), encoding="utf-8") as f:
    status, content = json.load(f)[key]
with open(os.path.join(os.environ["STUB_DIR"], "asked"), "a", encoding="utf-8") as f:
    f.write(key + "\n")
if not status:
    sys.exit(6)
with open(a[a.index("-o") + 1], "w", encoding="utf-8") as f:
    f.write(content)
print(status, end="")
"""
# A signature is good when it holds the binary's sha256
GPG = """#!/bin/sh
[ "$3" = --verify ] || exit 0
[ "$(cat "$4")" = "$(sha256sum "$5" | cut -d' ' -f1)" ] || exit 1
echo "[GNUPG:] VALIDSIG $STUB_FPR 2026-12-15 0"
"""


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class AwstoeDownload(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = t.name
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        os.makedirs(os.path.join(self.d, "tests"))
        os.symlink(os.path.join(REPO, "examples"), os.path.join(self.d, "examples"))
        os.symlink(os.path.join(HERE, "fixtures"), os.path.join(self.d, "tests", "fixtures"))
        for name, text in (("curl", CURL), ("gpg", GPG)):
            self.put(os.path.join(self.bin, name), text)
            os.chmod(os.path.join(self.bin, name), 0o755)
        with open(os.path.join(HERE, "awstoe-validate.sh"), encoding="utf-8") as f:
            script = f.read()
        self.fpr = re.search(r"^FPR=(\w+)$", script, re.MULTILINE).group(1)
        script, n = re.subn(r"^SHA256=\w+$", "SHA256=" + sha(AWSTOE), script, flags=re.MULTILINE)
        self.assertEqual(n, 1)
        self.script = os.path.join(self.d, "tests", "awstoe-validate.sh")
        self.put(self.script, script)
        self.newer = AWSTOE + "# a newer release\n"
        self.good = {"awstoe?pinned": [200, AWSTOE], "awstoe.sig?pinned": [200, sha(AWSTOE)],
                     "awstoe?latest": [200, self.newer], "awstoe.sig?latest": [200, sha(self.newer)]}

    @staticmethod
    def put(path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, name):
        try:
            with open(os.path.join(self.d, name), encoding="utf-8") as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def run_it(self, s3=None, event="pull_request"):
        """The script with S3 answering as self.good, <s3> over it, in a run for GitHub's <event>: (exit status,
        output). What the last run asked for and ran is forgotten first."""
        for name in ("ran", "asked"):
            self.put(os.path.join(self.d, name), "")
        self.put(os.path.join(self.d, "s3.json"), json.dumps({**self.good, **(s3 or {})}))
        env = {k: v for k, v in os.environ.items() if k != "AWSTOE"} | {
            "PATH": self.bin + os.pathsep + os.environ["PATH"], "GITHUB_ACTIONS": "true", "STUB_DIR": self.d,
            "STUB_FPR": self.fpr, "GITHUB_EVENT_NAME": event}
        r = subprocess.run(["bash", self.script], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=120)
        return r.returncode, r.stdout

    def refused(self, says, s3):
        rc, out = self.run_it(s3)
        self.assertEqual(rc, 1, out)
        self.assertIn(says, out)
        self.assertEqual(self.read("ran"), [], "the binary never ran")

    def test_the_pinned_version_is_used_while_its_served(self):
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertIn("as pinned", out)
        self.assertNotIn("::warning", out)
        self.assertEqual(self.read("asked"), ["awstoe?pinned", "awstoe.sig?pinned"], "latest/ not asked")
        self.assertIn("tests/fixtures/awstoe-invalid.yml", self.read("ran"))

    def test_a_pinned_version_no_longer_served_gives_way_to_latest_with_a_warning(self):
        for gone in ({"awstoe?pinned": [403, "denied"]}, {"awstoe?pinned": [404, "none"]},
                     {"awstoe.sig?pinned": [403, "denied"]}, {"awstoe.sig?pinned": [404, "none"]}):
            with self.subTest(gone):
                rc, out = self.run_it(gone)
                self.assertEqual(rc, 0, out)
                self.assertIn("::warning file=tests/awstoe-validate.sh::AWS no longer serves the pinned awstoe", out)
                self.assertIn(sha(self.newer), out, "the new release's sha256, for the pin")
                self.assertIn(f"signature by {self.fpr} checked", out)
                self.assertEqual(self.read("asked")[-2:], ["awstoe?latest", "awstoe.sig?latest"], "both files")
                self.assertTrue(self.read("ran"))

    def test_a_pinned_version_no_longer_served_fails_a_pushs_run_once_all_is_checked(self):
        gone = {"awstoe?pinned": [403, "denied"]}
        rc, out = self.run_it(gone, event="push")
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=tests/awstoe-validate.sh::the pinned awstoe is gone", out)
        self.assertIn("tests/fixtures/awstoe-invalid.yml", self.read("ran"), "every document checked first")
        rc, out = self.run_it(gone, event="workflow_dispatch")
        self.assertEqual(rc, 0, "a release isn't stopped: " + out)
        rc, out = self.run_it(event="push")
        self.assertEqual(rc, 0, "pinned and served: " + out)

    def test_latest_with_a_bad_signature_isnt_run(self):
        # The two files from different releases: AWS published between the two downloads
        for files in ({"awstoe.sig?latest": [200, sha(AWSTOE)]}, {"awstoe?latest": [200, AWSTOE]}):
            with self.subTest(files):
                self.refused("signature check failed", {"awstoe?pinned": [403, "denied"], **files})

    def test_latest_not_served_either_fails(self):
        for f in ("awstoe?latest", "awstoe.sig?latest"):
            with self.subTest(f):
                self.refused("neither the pinned version nor latest/", {"awstoe?pinned": [403, "x"], f: [403, "x"]})

    def test_any_other_failed_download_fails_without_asking_latest(self):
        for status, says in ((500, "HTTP 500"), (0, "download failed")):
            with self.subTest(status):
                self.refused(says, {"awstoe?pinned": [status, "x"]})
                self.assertNotIn("awstoe?latest", self.read("asked"))

    def test_a_pinned_file_with_another_sha256_or_a_bad_signature_isnt_run(self):
        self.refused("isn't the pinned", {"awstoe?pinned": [200, self.newer]})
        self.refused("signature check failed", {"awstoe.sig?pinned": [200, "x"]})


if __name__ == "__main__":
    unittest.main()
