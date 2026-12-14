"""tools/scan-site-data.sh: finds what it should, passes what it should.

The fixtures are built at run time from pieces, so this file itself holds no address, MAC or token for the
scanner to find when it scans the repo.
"""

import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCAN = os.path.join(HERE, "..", "tools", "scan-site-data.sh")


def dotted(*parts):
    return ".".join(str(p) for p in parts)


def coloned(*parts):
    return ":".join(parts)


class ScanSiteData(unittest.TestCase):
    def scan(self, content, *args, history=False):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "f.txt"), "w") as f:
                f.write(content)
            if history:
                env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
                for c in (["init", "-q"], ["add", "f.txt"], ["commit", "-qm", "one"], ["rm", "-q", "f.txt"],
                          ["commit", "-qm", "two"]):
                    subprocess.run(["git", "-C", d, *c], check=True, env=env)
            r = subprocess.run(["bash", SCAN, *args, d], check=False, capture_output=True, text=True)
            return r.returncode, r.stdout

    def assertHit(self, content, category, *args):
        code, out = self.scan(content, *args)
        self.assertEqual(code, 1, out)
        self.assertIn(category, out)

    def assertClean(self, content, *args):
        code, out = self.scan(content, *args)
        self.assertEqual(code, 0, out)

    def test_private_ipv4(self):
        for ip in (dotted(10, 1, 2, 3), dotted(172, 20, 0, 1), dotted(192, 168, 7, 9), dotted(100, 64, 0, 1)):
            self.assertHit(f"host {ip} here\n", "private-ipv4")

    def test_public_ipv4(self):
        self.assertHit(f"wan {dotted(8, 8, 4, 4)}\n", ": ipv4:")

    def test_documentation_ipv4_allowed(self):
        self.assertClean(" ".join([dotted(192, 0, 2, 10), dotted(198, 51, 100, 1), dotted(203, 0, 113, 5),
                                   dotted(127, 0, 0, 1), dotted(0, 0, 0, 0), dotted(255, 255, 255, 0)]) + "\n")

    def test_not_an_address(self):
        self.assertClean(f"version {dotted(1, 2, 3, 4, 5)} and {dotted(999, 1, 1, 1)}\n")

    def test_ipv6(self):
        self.assertHit("ula " + coloned("fd12", "3456", "789a", "", "1") + "\n", "private-ipv6")
        self.assertClean("docs " + "2001:db8::1 and a[1::2]\n")

    def test_mac(self):
        self.assertHit("mac " + coloned("bc", "24", "11", "aa", "bb", "cc") + "\n", "mac")
        self.assertClean("doc mac " + coloned("00", "00", "5e", "00", "53", "01") + "\n")

    def test_key_material(self):
        self.assertHit("-----" + "BEGIN OPENSSH PRIVATE KEY" + "-----\n", "pem-block")
        self.assertHit("ssh-" + "ed25519 AAAA" + "C3NzaC1lZDI1NTE5AAAAIExample" + " me\n", "ssh-public-key")

    def test_tokens_redacted(self):
        tok = "gh" + "p_" + "A" * 36
        code, out = self.scan(f"token {tok}\n")
        self.assertEqual(code, 1, out)
        self.assertIn("github-token", out)
        self.assertNotIn(tok, out)
        for t in ("xo" + "xb-" + "1" * 12, "github" + "_pat_" + "B" * 30, "op" + "s_" + "eyJ" + "C" * 30):
            self.assertHit(f"{t}\n", "token" if "pat" not in t else "github-pat")

    def test_a_1password_token_starts_a_word(self):
        tok = "op" + "s_" + "eyJ" + "D" * 30
        for line in (f"{tok}\n", f"OP_SERVICE_ACCOUNT_TOKEN={tok}\n", f"token: '{tok}'\n", f"x({tok})\n"):
            self.assertHit(line, "1password-token")
        self.assertClean("def test_a_run_that_sto" + "ps_the_build_when_its_parent_is_gone(self):\n")
        self.assertClean("the_" + "ops_" + "e" * 30 + "\n")

    def test_site_denylist(self):
        with tempfile.NamedTemporaryFile("w", suffix=".deny", delete=False) as f:
            f.write("# comment\n" + r"\bgw-" + "lab" + r"\b" + "\n")
        try:
            self.assertHit("ssh " + "gw-" + "lab now\n", "site-pattern", "--denylist", f.name)
            self.assertClean("ssh " + "gw-" + "laboratory now\n", "--denylist", f.name)
        finally:
            os.unlink(f.name)

    def test_the_repos_allowlist(self):
        """tools/site-data-allow (what the hook, CI and release.yml let through, from main) is no finding itself, and
        lets the release key's signers line through."""
        allow = os.path.join(HERE, "..", "tools", "site-data-allow")
        with open(allow, encoding="utf-8") as f:
            text = f.read()
        entries = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")]
        self.assertTrue(entries)
        code, out = self.scan(text)
        self.assertEqual(code, 0, out)
        line = 'pvebakery-release namespaces="git" ' + " ".join(("ssh" + "-ed25519", entries[0]))
        self.assertHit(line + "\n", "ssh-public-key")
        self.assertClean(line + "\n", "--allow", allow)

    def test_allowlist(self):
        ip = dotted(10, 9, 9, 9)
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("^" + ip.replace(".", r"\.") + "$\n")
        try:
            self.assertClean(f"{ip}\n", "--allow", f.name)
        finally:
            os.unlink(f.name)

    def test_history_finds_removed_lines(self):
        code, out = self.scan(f"gone {dotted(10, 3, 3, 3)}\n", "--history", history=True)
        self.assertEqual(code, 1, out)
        self.assertIn("history ", out)

    def test_usage_errors_exit_2_not_1(self):
        """1 means a finding; a usage error (an unreadable or bad list, --history outside a work tree) is 2."""
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.deny")
            bad = os.path.join(d, "bad.deny")
            with open(bad, "w") as f:
                f.write("(unclosed\n")
            latin1 = os.path.join(d, "latin1.deny")
            with open(latin1, "wb") as f:
                f.write(b"caf\xe9\n")
            for args in (("--denylist", missing), ("--denylist", bad), ("--allow", bad), ("--denylist", latin1),
                         ("--history",)):
                with self.subTest(args=args):
                    r = subprocess.run(["bash", SCAN, *args, d], check=False, capture_output=True, text=True)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertTrue(r.stderr.startswith("scan-site-data: "), r.stderr)

    def test_git_missing_exits_2(self):
        """A scan that couldn't run (git not on PATH for a work tree) is a usage error too, never a finding."""
        with tempfile.TemporaryDirectory() as d:
            py = os.path.join(os.path.dirname(SCAN), "scan_site_data.py")   # by path: PATH has no git, nor bash
            r = subprocess.run([sys.executable, "-I", py, "--history", d], check=False, capture_output=True,
                               text=True, env=dict(os.environ, PATH="/nonexistent"))
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
