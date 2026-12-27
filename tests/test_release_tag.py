"""tools/verify-release-tag.sh: what release.yml refuses to publish.

Each test builds a small repo in a temporary directory: main with a merged PR (a merge commit whose second parent is
a branch commit), throwaway SSH keys, and tags made with `git tag -s`. Nothing touches this checkout's own tags.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
VERIFY = os.path.join(HERE, "..", "tools", "verify-release-tag.sh")
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen (openssh-client)")
class VerifyReleaseTag(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = os.path.join(t.name, "repo")
        os.mkdir(self.d)
        self.keys = {}
        for name in ("release", "other"):
            k = os.path.join(t.name, name)
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", k], check=True)
            with open(k + ".pub", encoding="utf-8") as f:
                self.keys[name] = (k, f.read().split()[:2])
        self.signers = os.path.join(t.name, "allowed_signers")
        self.allow("release")
        self.git("init", "-q", "-b", "main")
        self.commit("0.1.0", "one")
        self.git("checkout", "-q", "-b", "pr")
        self.commit("0.1.0", "on the branch")
        self.branch_commit = self.head()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request from pr", "pr")
        self.merge = self.head()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.d, *args], check=True, env=ENV, capture_output=True,
                              text=True).stdout.strip()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def commit(self, version, msg):
        with open(os.path.join(self.d, "VERSION"), "w", encoding="utf-8") as f:
            f.write(version + "\n")
        with open(os.path.join(self.d, "f"), "a", encoding="utf-8") as f:
            f.write(msg + "\n")
        self.git("add", "VERSION", "f")
        self.git("commit", "-q", "-m", msg)

    def allow(self, *names, text=None):
        with open(self.signers, "w", encoding="utf-8") as f:
            f.write("# who may sign a release\n")
            f.write(text if text is not None else
                    "".join(f'{n} namespaces="git" {" ".join(self.keys[n][1])}\n' for n in names))

    def tag(self, tag, at=None, key="release", sign="signed"):
        how = {"signed": ["-s"], "annotated": ["-a"], "lightweight": []}[sign]
        self.git("-c", "gpg.format=ssh", "-c", f"user.signingkey={self.keys[key][0]}", "tag", *how,
                 *(["-m", f"pvebakery {tag}"] if how else []), tag, at or self.merge)

    def verify(self, tag, **env):
        r = subprocess.run(["bash", VERIFY, tag, self.signers, "main"], cwd=self.d, env=ENV | env, capture_output=True,
                           text=True, check=False)
        return r.returncode, r.stdout + r.stderr

    def assertRefused(self, tag, why, **env):
        code, out = self.verify(tag, **env)
        self.assertEqual(code, 1, out)
        self.assertIn(why, out)

    def test_a_signed_tag_of_a_merge_on_main_passes(self):
        self.tag("v0.1.0")
        code, out = self.verify("v0.1.0")
        self.assertEqual(code, 0, out)
        self.assertIn(f"v0.1.0: signed by an allowed key, VERSION 0.1.0, {self.merge[:12]} on main", out)

    def test_any_allowed_key_passes(self):
        self.allow("other", "release")
        self.tag("v0.1.0", key="other")
        self.assertEqual(self.verify("v0.1.0")[0], 0)

    def test_an_unsigned_annotated_tag_is_refused(self):
        self.tag("v0.1.0", sign="annotated")
        self.assertRefused("v0.1.0", "isn't signed by a key in")

    def test_a_lightweight_tag_is_refused(self):
        self.tag("v0.1.0", sign="lightweight")
        self.assertRefused("v0.1.0", "isn't an annotated tag")

    def test_a_key_not_in_the_file_is_refused(self):
        self.tag("v0.1.0", key="other")
        self.assertRefused("v0.1.0", "isn't signed by a key in")

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgconf"), "needs gpg")
    def test_a_pgp_signature_is_refused_even_one_git_verifies(self):
        """git verify-tag takes any key in the caller's PGP keyring: only an SSH key in the file may sign a release."""
        home = os.path.join(os.path.dirname(self.d), "g")
        os.mkdir(home, 0o700)
        env = {"GNUPGHOME": home}
        self.addCleanup(subprocess.run, ["gpgconf", "--kill", "all"], env=ENV | env, check=False, capture_output=True)
        subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "", "--quick-gen-key",
                        "release <release@example.org>", "ed25519", "sign", "never"], env=ENV | env, check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", self.d, "-c", "gpg.format=openpgp", "-c", "user.signingkey=release@example.org",
                        "tag", "-s", "-m", "pvebakery v0.1.0", "v0.1.0", self.merge], env=ENV | env, check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", self.d, "verify-tag", "v0.1.0"], env=ENV | env, check=True, capture_output=True)
        self.assertRefused("v0.1.0", "isn't signed by a key in", **env)

    def test_a_signed_tag_under_another_name_is_refused(self):
        """The signature covers the name in the tag object, not the ref it was pushed as."""
        self.tag("v0.1.0-rc1")
        self.git("update-ref", "refs/tags/v0.1.0", self.git("rev-parse", "refs/tags/v0.1.0-rc1"))
        self.assertRefused("v0.1.0", "was signed as v0.1.0-rc1")

    def test_no_allowed_signer_is_refused(self):
        self.tag("v0.1.0")
        self.allow(text="")
        self.assertRefused("v0.1.0", "no allowed signer in")
        os.remove(self.signers)
        self.assertRefused("v0.1.0", "no allowed signer in")

    def test_a_commit_only_on_the_branch_is_refused(self):
        self.tag("v0.1.0", at=self.branch_commit)
        self.assertRefused("v0.1.0", "isn't on main's first-parent history")

    def test_the_tag_must_match_version(self):
        self.tag("v0.2.0")
        self.assertRefused("v0.2.0", "its VERSION says 0.1.0")

    def test_the_tag_must_be_a_version(self):
        for tag, why in (("v0.0.0", "0.0.0 means unreleased"), ("v1.0", "isn't vX.Y.Z"), ("0.1.0", "isn't vX.Y.Z")):
            with self.subTest(tag=tag):
                self.assertRefused(tag, why)

    def test_a_missing_tag_is_refused(self):
        self.assertRefused("v0.1.0", "isn't an annotated tag")


class AllowedSigners(unittest.TestCase):
    def test_the_repos_signers_file_is_well_formed(self):
        """The checkout's .github/allowed_signers (main's copy is what release.yml reads, so this checks it once the
        file merges): each key line ssh-keygen's format, namespace git."""
        with open(os.path.join(HERE, "..", ".github", "allowed_signers"), encoding="utf-8") as f:
            keys = [line.split() for line in f if line.strip() and not line.startswith("#")]
        self.assertTrue(keys, "at least one signer, or every tag is refused")
        for k in keys:
            with self.subTest(principal=k[0]):
                self.assertEqual(len(k), 4, k)
                self.assertEqual(k[1], 'namespaces="git"')
                self.assertIn(k[2], ("ssh-ed25519", "sk-ssh-ed25519@openssh.com"))


if __name__ == "__main__":
    unittest.main()
