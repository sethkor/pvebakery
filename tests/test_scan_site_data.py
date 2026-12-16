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
            self.assertTrue(r.stderr.startswith("scan-site-data: the scan didn't run: "), r.stderr)

    def fake_git(self, d, fail):
        """A git on PATH that says <d>'s tree is a work tree and fails <fail> (ls-files or log), listing nothing."""
        bindir = os.path.join(d, "bin")
        os.mkdir(bindir)
        with open(os.path.join(bindir, "git"), "w") as f:
            f.write(f'#!/bin/sh\ncase " $* " in *" rev-parse "*) echo true;; *" {fail} "*) exit 128;; esac\n')
        os.chmod(os.path.join(bindir, "git"), 0o755)
        return dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"])

    def test_git_failing_exits_2(self):
        py = os.path.join(os.path.dirname(SCAN), "scan_site_data.py")
        for fail, args, said in (("ls-files", (), "the scan didn't run: CalledProcessError"),
                                 ("log", ("--history",), "git log failed")):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as d:
                tree = os.path.join(d, "tree")
                os.mkdir(tree)
                r = subprocess.run([sys.executable, "-I", py, *args, tree], check=False, capture_output=True,
                                   text=True, env=self.fake_git(d, fail))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(f"scan-site-data: {said}", r.stderr)

    def test_history_sees_through_gitattributes(self):
        """A later .gitattributes marking every file binary, or -diff, doesn't hide an earlier patch."""
        for attr in ("* binary", "* -diff"):
            with self.subTest(attr=attr), tempfile.TemporaryDirectory() as d:
                env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
                with open(os.path.join(d, "f.txt"), "w") as f:
                    f.write(f"gone {dotted(10, 3, 3, 3)}\n")
                with open(os.path.join(d, ".gitattributes"), "w") as f:
                    f.write(attr + "\n")
                for c in (["init", "-q"], ["add", "f.txt"], ["commit", "-qm", "one"], ["rm", "-q", "f.txt"],
                          ["add", ".gitattributes"], ["commit", "-qm", "two"]):
                    subprocess.run(["git", "-C", d, *c], check=True, env=env)
                r = subprocess.run(["bash", SCAN, "--history", d], check=False, capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("history ", r.stdout)

    def test_history_binary_doesnt_hide_the_rest(self):
        """A real binary file in a commit (its bytes scanned too, under --text) doesn't stop the other patches being
        scanned."""
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
            with open(os.path.join(d, "f.txt"), "w") as f:
                f.write(f"gone {dotted(10, 5, 5, 5)}\n")
            with open(os.path.join(d, "x.png"), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n\0\0\0")
            for c in (["init", "-q"], ["add", "."], ["commit", "-qm", "one"], ["rm", "-q", "f.txt"],
                      ["commit", "-qm", "two"]):
                subprocess.run(["git", "-C", d, *c], check=True, env=env)
            r = subprocess.run(["bash", SCAN, "--history", d], check=False, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("history ", r.stdout)

    def test_history_scans_a_binary_files_bytes(self):
        """A finding inside a file git takes for binary (it holds NULs) is reported: --text, not "Binary files
        differ"."""
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
            with open(os.path.join(d, "x.bin"), "wb") as f:
                f.write(b"\0\1\2 at " + dotted(10, 5, 5, 5).encode() + b" \0\3\n")
            for c in (["init", "-q"], ["add", "."], ["commit", "-qm", "one"], ["rm", "-q", "x.bin"],
                      ["commit", "-qm", "two"]):
                subprocess.run(["git", "-C", d, *c], check=True, env=env)
            r = subprocess.run(["bash", SCAN, "--history", d], check=False, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("history ", r.stdout)

    def test_history_sees_a_merges_own_change(self):
        """A line added only in a merge commit (no parent has it) is scanned."""
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
            run = lambda *c: subprocess.run(["git", "-C", d, *c], check=True, env=env, capture_output=True)
            with open(os.path.join(d, "b"), "w") as f:
                f.write("x\n")
            run("init", "-q", "-b", "main")
            run("add", "b")
            run("commit", "-qm", "base")
            run("checkout", "-qb", "side")
            with open(os.path.join(d, "a"), "w") as f:
                f.write("a\n")
            run("add", "a")
            run("commit", "-qm", "a")
            run("checkout", "-q", "main")
            with open(os.path.join(d, "b"), "a") as f:
                f.write("b\n")
            run("commit", "-qam", "b")
            run("merge", "-q", "--no-ff", "--no-commit", "side")
            with open(os.path.join(d, "b"), "a") as f:
                f.write(f"merge {dotted(10, 4, 4, 4)}\n")
            run("commit", "-qam", "m")
            with open(os.path.join(d, "b"), "w") as f:   # gone from the tree: only the merge's patch has it
                f.write("x\n")
            run("commit", "-qam", "later")
            r = subprocess.run(["bash", SCAN, "--history", d], check=False, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertGreaterEqual(r.stdout.count("history "), 2, r.stdout)   # the merge adds it, "later" removes it


if __name__ == "__main__":
    unittest.main()
