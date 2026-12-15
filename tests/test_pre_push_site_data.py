"""tools/pre-push-site-data.sh: which refs a push may carry, and what it scans for a tag.

Each test builds a small repo in a temporary directory: `main` holding tools/scan_site_data.py (the hook runs main's
copy), an origin/main remote-tracking ref with origin/HEAD pointing at it, and a commit on a side branch. The hook
reads git's pre-push lines on stdin, as git would give them; nothing is pushed anywhere.
"""

import os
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

    def tag(self, name, at, msg=None, signed=False, **env):
        """A tag: lightweight without msg, annotated with it, signed (a throwaway SSH key) with signed=True."""
        if msg is None:
            self.git("tag", name, at)
        elif signed:
            key = os.path.join(self.t, "key")
            if not os.path.exists(key):
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "release", "-f", key],
                               check=True)
            self.git("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "tag", "-s", "-m", msg, name, at,
                     **env)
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

    def test_a_trailing_block_that_isnt_base64_is_scanned(self):
        """A line no signature holds (base64 has no spaces), so the block is the message's, and scanned."""
        sha = self.tag("v0.1.0", self.main, f"pvebakery v0.1.0\n\n{SIG % 'BEGIN'}\nbuilt at {WORD}\n{SIG % 'END'}")
        self.assertRefused([("refs/tags/v0.1.0", sha)], "site-pattern")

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

    def test_a_deletion_passes(self):
        code, out = self.push(("refs/tags/v0.1.0", ZERO))
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
