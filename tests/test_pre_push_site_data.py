"""tools/pre-push-site-data.sh: which refs a push may carry, and what it scans for a tag.

Each test builds a small repo in a temporary directory: `main` holding tools/scan_site_data.py (the hook runs main's
copy) and, with ssh-keygen, a .github/allowed_signers listing a throwaway release key; an origin/main remote-tracking
ref with origin/HEAD pointing at it; and a commit on a side branch. The hook reads git's pre-push lines on stdin, as
git would give them; nothing is pushed anywhere.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "..", "tools")
HOOK = os.path.join(TOOLS, "pre-push-site-data.sh")
ZERO = "0" * 40
WORD = "zebrafinch"   # the test denylist's one entry
ORIGIN = "git@example.com:o/r.git"
SIG = "-" * 5 + "%s SSH SIGNATURE" + "-" * 5   # split, so this file holds no armour line of its own
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "CLAUDECODE"} | {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class PrePushSiteData(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.t = t.name
        self.d = os.path.join(t.name, "repo")
        os.makedirs(os.path.join(self.d, "tools"))
        shutil.copy(os.path.join(TOOLS, "scan_site_data.py"), os.path.join(self.d, "tools"))
        self.deny = os.path.join(t.name, "denylist")
        with open(self.deny, "w", encoding="utf-8") as f:
            f.write(WORD + "\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "tools")
        if shutil.which("ssh-keygen"):
            self.key = self.sshkey("key")
            os.makedirs(os.path.join(self.d, ".github"))
            with open(self.key + ".pub", encoding="utf-8") as f:
                pub = f.read()
            with open(os.path.join(self.d, ".github", "allowed_signers"), "w", encoding="utf-8") as f:
                f.write(f'release namespaces="git" {pub}')
            # main allows its release key, as CONTRIBUTING's key procedure says, so a branch push's tree scan passes
            with open(os.path.join(self.d, "tools", "site-data-allow"), "w", encoding="utf-8") as f:
                f.write(re.escape(pub.split()[1]) + "\n")
            self.git("add", ".github", "tools")
        self.git("commit", "-q", "-m", "one")
        self.main = self.head()
        self.git("update-ref", "refs/remotes/origin/main", self.main)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("checkout", "-q", "-b", "side")
        self.git("commit", "-q", "--allow-empty", "-m", "off main")
        self.side = self.head()
        self.git("checkout", "-q", "main")

    def git(self, *args, **env):
        return subprocess.run(["git", "-C", self.d, *args], check=True, env=ENV | env, capture_output=True,
                              text=True).stdout.strip()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def sshkey(self, name, *how):
        """A throwaway key's path: Ed25519, or as <how> says (ssh-keygen options)."""
        key = os.path.join(self.t, name)
        subprocess.run(["ssh-keygen", "-q", *(how or ("-t", "ed25519")), "-N", "", "-C", name, "-f", key], check=True)
        return key

    def tag(self, name, at, msg=None, signed=False, key=None, **env):
        """A tag: lightweight without msg, annotated with it, signed with signed=True: by the release key in main's
        allowed_signers, or by key (an SSH key's path)."""
        if msg is None:
            self.git("tag", name, at)
        elif signed:
            self.git("-c", "gpg.format=ssh", "-c", f"user.signingkey={key or self.key}", "tag", "-s", "-m", msg,
                     name, at, **env)
        else:
            self.git("tag", "-a", "-m", msg, name, at, **env)
        return self.git("rev-parse", f"refs/tags/{name}")

    def push(self, *refs, remote="origin", url=ORIGIN, **env):
        """Runs the hook with one stdin line per (ref, sha), as `git push <remote> <ref>` would."""
        lines = "".join(f"{ref} {sha} {ref} {ZERO}\n" for ref, sha in refs)
        r = subprocess.run(["sh", HOOK, remote, url], cwd=self.d, input=lines,
                           env=ENV | {"PVEBAKERY_DENYLIST": self.deny} | env, capture_output=True, text=True,
                           check=False)
        return r.returncode, r.stdout + r.stderr

    def assertRefused(self, refs, why, **env):
        code, out = self.push(*refs, **env)
        self.assertEqual(code, 1, out)
        self.assertIn(why, out)

    def test_an_annotated_tag_on_main_passes(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        code, out = self.push(("refs/tags/v0.1.0", sha))
        self.assertEqual(code, 0, out)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
    def test_a_signed_tag_on_main_passes_its_signature_unscanned(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0", signed=True)
        self.assertIn("-" * 5 + "BEGIN SSH SIGNATURE" + "-" * 5, self.git("cat-file", "tag", sha))
        code, out = self.push(("refs/tags/v0.1.0", sha))
        self.assertEqual(code, 0, out)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
    def test_a_tag_signed_by_an_rsa_key_passes_once_main_lists_it(self):
        """RSA, as the release key is. Listing it in place of the first key refuses that one's tags."""
        rsa = self.sshkey("rsa", "-t", "rsa", "-b", "3072")
        self.assertRefused([("refs/tags/v0.1.0", self.tag("v0.1.0", self.main, "one", signed=True, key=rsa))],
                           "its signature doesn't verify")
        with open(rsa + ".pub", encoding="utf-8") as f:
            pub = f.read()
        with open(os.path.join(self.d, ".github", "allowed_signers"), "w", encoding="utf-8") as f:
            f.write(f'release namespaces="git" {pub}')
        self.git("commit", "-q", "-a", "-m", "the new release key")
        self.git("update-ref", "refs/remotes/origin/main", self.head())
        code, out = self.push(("refs/tags/v0.2.0", self.tag("v0.2.0", self.head(), "two", signed=True, key=rsa)))
        self.assertEqual(code, 0, out)
        self.assertRefused([("refs/tags/v0.3.0", self.tag("v0.3.0", self.head(), "three", signed=True))],
                           "its signature doesn't verify")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
    def test_a_tag_signed_by_a_key_not_in_mains_allowed_signers_is_refused(self):
        """Refused, naming the local main's allowed_signers as the list that counts, and showing git verify-tag's own
        reason (its stderr) under the refusal."""
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0", signed=True, key=self.sshkey("other"))
        code, out = self.push(("refs/tags/v0.1.0", sha))
        self.assertEqual(code, 1, out)
        self.assertIn("its signature doesn't verify (an SSH key in your local main's", out)
        said = out.split("pre-push: git verify-tag said:\n", 1)
        self.assertEqual(len(said), 2, out)
        self.assertRegex(said[1], r"^  \S", "verify-tag's stderr, indented")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
    def test_text_after_a_verified_signature_is_scanned(self):
        """A good signature with a line written after its END line (by hand: git never does), on its own or closed
        by a second END line the verifier would ignore: refused and scanned."""
        signed = self.git("cat-file", "tag", self.tag("v0.1.0", self.main, "pvebakery v0.1.0", signed=True))
        for extra in f"{WORD}\n", f"{WORD}\n{SIG % 'END'}\n":
            with self.subTest(extra=extra):
                sha = subprocess.run(["git", "-C", self.d, "hash-object", "-t", "tag", "-w", "--literally",
                                      "--stdin"], input=f"{signed}\n{extra}", env=ENV, check=True,
                                     capture_output=True, text=True).stdout.strip()
                code, out = self.push(("refs/tags/v0.1.0", sha))
                self.assertEqual(code, 1, out)
                self.assertIn("its signature doesn't verify", out)
                self.assertIn("site-pattern", out)

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgconf"), "needs gpg")
    def test_a_pgp_signature_with_armour_headers_passes_when_it_verifies(self):
        """GnuPG's Comment: and Version: lines inside the block: a signature git verifies passes, its base64 left
        out of the scan but its armour headers (free text the signature doesn't cover) scanned."""
        home, empty = os.path.join(self.t, "g"), os.path.join(self.t, "nokeys")
        for h in home, empty:
            os.mkdir(h, 0o700)
            self.addCleanup(subprocess.run, ["gpgconf", "--kill", "all"], env=ENV | {"GNUPGHOME": h}, check=False,
                            capture_output=True)
        env = {"GNUPGHOME": home}
        conf = os.path.join(home, "gpg.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write("comment pvebakery test\nemit-version\n")
        subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "", "--quick-gen-key",
                        "release <release@example.org>", "ed25519", "sign", "never"], env=ENV | env, check=True,
                       capture_output=True)
        self.git("-c", "gpg.format=openpgp", "-c", "user.signingkey=release@example.org", "tag", "-s", "-m",
                 "pvebakery v0.1.0", "v0.1.0", self.main, **env)
        sha = self.git("rev-parse", "refs/tags/v0.1.0")
        self.assertIn("Comment: pvebakery test", self.git("cat-file", "tag", sha))
        code, out = self.push(("refs/tags/v0.1.0", sha), **env)
        self.assertEqual(code, 0, out)
        code, out = self.push(("refs/tags/v0.1.0", sha), GNUPGHOME=empty)
        self.assertEqual(code, 1, out)
        self.assertIn("its signature doesn't verify", out)
        with open(conf, "w", encoding="utf-8") as f:
            f.write(f"comment built at {WORD}\n")
        self.git("-c", "gpg.format=openpgp", "-c", "user.signingkey=release@example.org", "tag", "-s", "-m",
                 "pvebakery v0.1.1", "v0.1.1", self.main, **env)
        sha = self.git("rev-parse", "refs/tags/v0.1.1")
        self.assertIn(f"Comment: built at {WORD}", self.git("cat-file", "tag", sha))
        self.assertRefused([("refs/tags/v0.1.1", sha)], "site-pattern", **env)

    def test_a_lightweight_tag_on_main_passes(self):
        code, out = self.push(("refs/tags/v0.1.0", self.tag("v0.1.0", self.main)))
        self.assertEqual(code, 0, out)

    def test_a_tag_of_an_older_main_commit_passes(self):
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.git("update-ref", "refs/remotes/origin/main", self.head())
        code, out = self.push(("refs/tags/v0.1.0", self.tag("v0.1.0", self.main, "pvebakery v0.1.0")))
        self.assertEqual(code, 0, out)

    def test_a_denylisted_word_in_the_message_refuses(self):
        sha = self.tag("v0.1.0", self.main, f"pvebakery v0.1.0\n\nbuilt at {WORD}")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
    def test_a_denylisted_word_in_a_signed_message_refuses(self):
        sha = self.tag("v0.1.0", self.main, f"pvebakery v0.1.0 {WORD}", signed=True)
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    def test_a_denylisted_word_in_the_name_refuses(self):
        sha = self.tag(f"v0.1.0-{WORD}", self.main)
        self.assertRefused([(f"refs/tags/v0.1.0-{WORD}", sha)], "site-pattern")

    def test_a_denylisted_word_in_the_tagger_refuses(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0", GIT_COMMITTER_EMAIL=f"t@{WORD}.example.org")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    def test_a_denylisted_word_in_the_objects_own_tag_name_refuses(self):
        """The tag object's own name, which can differ from the ref it's pushed as."""
        sha = self.tag(f"v0.1.0-{WORD}", self.main, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    def test_a_tag_off_the_default_branch_is_refused(self):
        sha = self.tag("v0.1.0", self.side, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "isn't on the remote's default branch")

    def test_no_default_branch_refuses_a_tag(self):
        self.git("symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "none found")

    def test_the_remote_tracking_head_is_the_default_branch(self):
        """origin/HEAD names the default branch, even where another origin/main would refuse the tag."""
        self.git("update-ref", "refs/remotes/origin/trunk", self.side)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        code, out = self.push(("refs/tags/v0.1.0", self.tag("v0.1.0", self.side, "pvebakery v0.1.0")))
        self.assertEqual(code, 0, out)

    def test_another_remote_never_uses_origins_default_branch(self):
        """A remote with no default branch of its own: origin/main having the commit says nothing about it."""
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "none found", remote="fork", url="git@example.com:f/r.git")

    def test_another_remotes_own_main_is_its_default_branch(self):
        self.git("update-ref", "refs/remotes/fork/main", self.main)
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        code, out = self.push(("refs/tags/v0.1.0", sha), remote="fork", url="git@example.com:f/r.git")
        self.assertEqual(code, 0, out)

    def test_a_push_to_origins_url_uses_origins_default_branch(self):
        self.git("remote", "add", "origin", ORIGIN)
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        code, out = self.push(("refs/tags/v0.1.0", sha), remote=ORIGIN, url=ORIGIN)
        self.assertEqual(code, 0, out)

    def test_a_signature_block_quoted_in_the_message_hides_nothing_after_it(self):
        msg = f"pvebakery v0.1.0\n\n{SIG % 'BEGIN'}\nAAAA\n{SIG % 'END'}\n\nbuilt at {WORD}"
        sha = self.tag("v0.1.0", self.main, msg)
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    def test_a_made_up_signature_on_an_unsigned_tag_is_refused_and_scanned(self):
        """A trailing block git doesn't verify is the message's: refused, and every line of it scanned, even one of
        bare letters as a real signature's are."""
        sha = self.tag("v0.1.0", self.main, f"pvebakery v0.1.0\n\n{SIG % 'BEGIN'}\n{WORD}\n{SIG % 'END'}")
        code, out = self.push(("refs/tags/v0.1.0", sha))
        self.assertEqual(code, 1, out)
        self.assertIn("its signature doesn't verify", out)
        self.assertIn("site-pattern", out)

    def test_a_nul_in_the_message_doesnt_hide_it(self):
        """A NUL would make the scan skip the tag text as binary; it's stripped, as the log's are."""
        body = (f"object {self.main}\ntype commit\ntag v0.1.0\ntagger t <t@example.org> 0 +0000\n\n"
                f"pvebakery v0.1.0\0 built at {WORD}\n").encode()
        sha = subprocess.run(["git", "-C", self.d, "hash-object", "-t", "tag", "-w", "--literally", "--stdin"],
                             input=body, env=ENV, check=True, capture_output=True).stdout.decode().strip()
        self.git("update-ref", "refs/tags/v0.1.0", sha)
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

    def test_a_tag_of_a_tag_is_refused(self):
        self.tag("inner", self.main, "inner")
        sha = self.tag("v0.1.0", "inner", "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "tag of something other than a commit")

    def test_a_coding_agents_session_pushes_no_tag(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "pushes no tag", CLAUDECODE="1")

    def test_a_branch_that_isnt_head_is_still_refused(self):
        self.assertRefused([("refs/heads/side", self.side)], "isn't this checkout's HEAD")

    def test_a_refused_branch_refuses_the_tag_pushed_with_it(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        self.assertRefused([("refs/tags/v0.1.0", sha), ("refs/heads/side", self.side)],
                           "isn't this checkout's HEAD")

    def test_an_unborn_head_is_no_error(self):
        sha = self.tag("v0.1.0", self.main, "pvebakery v0.1.0")
        self.git("checkout", "-q", "--orphan", "fresh")
        code, out = self.push(("refs/tags/v0.1.0", sha))
        self.assertEqual(code, 0, out)
        self.assertNotIn("fatal", out)
        self.assertNotIn("ambiguous", out)
        self.assertRefused([("refs/heads/side", self.side)], "isn't this checkout's HEAD")

    def test_a_denylisted_word_in_a_binary_file_refuses(self):
        """A file git takes for binary (it holds NULs) is scanned too, as --history does; the hook strips its NULs."""
        with open(os.path.join(self.d, "data.bin"), "wb") as f:
            f.write(b"\0\1\2 " + WORD.encode() + b" \0\3\n")
        self.git("add", "data.bin")
        self.git("commit", "-q", "-m", "a binary")
        self.assertRefused([("refs/heads/main", self.head())], "site-pattern")

    def test_a_denylisted_word_in_the_branchs_name_refuses(self):
        """The name is published with the push, even one that adds no commit."""
        self.assertRefused([(f"refs/heads/fix-{WORD}", self.main)], "site-pattern")
        code, out = self.push(("refs/heads/fix-it", self.main))
        self.assertEqual(code, 0, out)

    def test_a_deletion_passes(self):
        code, out = self.push(("refs/tags/v0.1.0", ZERO))
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
