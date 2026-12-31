"""The SSH key types a launch template can name (pvebakery.sshkeys): a public key checked to be exactly one key of its
type, and the shell that makes one in a guest and checks that sshd loads it.

`blob` makes a key of each type from OpenSSH's documented layout with made-up bytes, so every type is tested whatever
OpenSSH is here. ssh-keygen's own keys are tested too, for the types this one has: Debian 12's and 13's have
no ML-DSA."""
import base64
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

from bakery import pk

TYPES = ("ed25519", "ecdsa-p384", "mldsa44-ed25519", "mldsa87-p384")
KEYGEN = shutil.which("ssh-keygen")


def ssh_string(b):
    return struct.pack(">I", len(b)) + b


def blob(t, n=7, point=b"\x04", curve=b"nistp384"):
    """A public key blob of type <t>, its key material bytes of <n>."""
    x = bytes([n])
    return {
        "ed25519": lambda: ssh_string(b"ssh-ed25519") + ssh_string(x * 32),
        "ecdsa-p384": lambda: ssh_string(b"ecdsa-sha2-nistp384") + ssh_string(curve) + ssh_string(point + x * 96),
        "mldsa44-ed25519": lambda: ssh_string(b"ssh-mldsa44-ed25519") + ssh_string(x * 1344),
        "mldsa87-p384": lambda: ssh_string(b"ssh-mldsa87-p384") + ssh_string(x * 2592 + ssh_string(point + x * 96)),
    }[t]()


def line(t, b=None):
    """`<algorithm> <base64>` for type <t>, its blob <b> if given."""
    b = blob(t) if b is None else b
    name = blob(t)[4:4 + struct.unpack(">I", blob(t)[:4])[0]].decode()
    return f"{name} {base64.b64encode(b).decode()}"


class PublicKeys(unittest.TestCase):
    def test_every_type_is_known(self):
        self.assertEqual(tuple(pk.KEY_TYPES), TYPES)
        self.assertEqual([k.algorithm for k in pk.KEY_TYPES.values()],
                         ["ssh-ed25519", "ecdsa-sha2-nistp384", "ssh-mldsa44-ed25519", "ssh-mldsa87-p384"])

    def test_one_key_of_the_type_is_taken_without_its_comment(self):
        for t in TYPES:
            with self.subTest(t):
                self.assertEqual(pk.public_key(line(t) + " root@x\n\n", "k", (t,)), line(t))
                self.assertEqual(pk.public_key(line(t), "k", TYPES), line(t))

    def test_another_type_is_refused(self):
        for t in TYPES:
            for other in TYPES:
                if other != t:
                    with self.subTest(t, given=other), self.assertRaises(pk.BuildFailed) as e:
                        pk.public_key(line(other), "k", (t,))
                    self.assertEqual(e.exception.detail, f"k isn't one {t} public key")

    def test_no_type_named_is_ed25519_as_before(self):
        self.assertEqual(pk.public_key(line("ed25519"), "k"), line("ed25519"))
        with self.assertRaises(pk.BuildFailed) as e:
            pk.public_key(line("ecdsa-p384"), "k")
        self.assertEqual(e.exception.detail, "k isn't one ed25519 public key")

    def test_anything_that_isnt_exactly_one_key_is_refused(self):
        for t in TYPES:
            good, b = line(t), blob(t)
            name = good.split()[0]
            bad = {"nothing": "", "no blob": name, "two keys": f"{good}\n{good}",
                   "options": f'restrict,command="x" {good}',
                   "not base64": f"{name} ****", "a byte short": line(t, b[:-1]), "a byte more": line(t, b + b"\0"),
                   "the name alone": line(t, ssh_string(name.encode())),
                   "a certificate": good.replace(name, name + "-cert", 1),
                   "a vendor name": good.replace(name, name + "@openssh.com", 1),
                   "another type's blob": line(t, blob(TYPES[TYPES.index(t) - 1]))}
            if "p384" in t:
                bad["a compressed point"] = line(t, blob(t, point=b"\x02"))
            if t == "ecdsa-p384":
                bad["another curve's name"] = line(t, blob(t, curve=b"nistp256"))
            for what, text in bad.items():
                with self.subTest(t, what=what), self.assertRaises(pk.BuildFailed) as e:
                    pk.public_key(text, "k", TYPES)
                self.assertNotIn("AAAA", e.exception.detail, "never the text")

    def test_a_p256_or_rsa_key_is_refused(self):
        p256 = ssh_string(b"ecdsa-sha2-nistp256") + ssh_string(b"nistp256") + ssh_string(b"\x04" + b"x" * 64)
        rsa = ssh_string(b"ssh-rsa") + ssh_string(b"\1\0\1") + ssh_string(b"\0" + b"\xff" * 512)
        for name, b in (("ecdsa-sha2-nistp256", p256), ("ssh-rsa", rsa)):
            text = f"{name} {base64.b64encode(b).decode()}"
            with self.subTest(text[:20]), self.assertRaises(pk.BuildFailed):
                pk.public_key(text, "k", TYPES)


@unittest.skipUnless(KEYGEN, "needs ssh-keygen (openssh-client)")
class GuestShell(unittest.TestCase):
    """The scripts a guest runs, run here on a temporary directory in place of /etc/ssh, with this system's ssh-keygen
    and a stand-in sshd whose -T prints what the test gives it."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = t.name

    def sh(self, script, sshd="", algs="ssh-ed25519,ecdsa-sha2-nistp384,ssh-mldsa87-p384"):
        fake = os.path.join(self.d, "sshd")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\n[ \"$1\" = -T ] || exit 9\ncat <<'EOF'\nport 22\n{sshd}"
                    f"hostkeyalgorithms ssh-ed25519-cert-v01@openssh.com,{algs}\nusedns no\nEOF\n")
        os.chmod(fake, 0o755)
        for a, b in (("/etc/ssh", self.d), ("/usr/sbin/sshd", fake), ("/run/sshd", os.path.join(self.d, "run"))):
            script = script.replace(a, b)
        return subprocess.run(["sh", "-c", "set -eu\ncd " + self.d + "\n" + script], capture_output=True, text=True,
                              check=False)

    def make(self, t):
        """A key of type <t> made by make_script, or skip the subtest's type: this ssh-keygen lacks it."""
        p = self.sh(pk.make_script(t))
        if p.returncode and pk.KEY_TYPES[t].since and "unknown key type" in p.stderr:
            return False
        self.assertEqual(p.returncode, 0, p.stderr)
        return True

    def test_ssh_keygens_own_keys_are_taken(self):
        made = []
        for t in TYPES:
            with self.subTest(t):
                if self.make(t):
                    made.append(t)
                    with open(os.path.join(self.d, pk.KEY_TYPES[t].file + ".pub"), encoding="utf-8") as f:
                        text = f.read()
                    self.assertEqual(pk.public_key(text, "k", (t,)), " ".join(text.split()[:2]))
        self.assertLessEqual({"ed25519", "ecdsa-p384"}, set(made), "every OpenSSH here has these")

    def test_a_p256_key_under_the_name_is_replaced(self):
        f = os.path.join(self.d, "ssh_host_ecdsa_key")
        subprocess.run([KEYGEN, "-q", "-t", "ecdsa", "-b", "256", "-N", "", "-f", f], check=True)
        self.assertTrue(self.make("ecdsa-p384"))
        with open(f + ".pub", encoding="utf-8") as fh:
            pk.public_key(fh.read(), "k", ("ecdsa-p384",))

    def test_sshd_must_be_set_to_the_keys(self):
        types = ("ed25519", "ecdsa-p384")
        for t in types:
            self.make(t)
        a, b = (f"{self.d}/{pk.KEY_TYPES[t].file}" for t in types)
        for word in ("hostkey", "HostKey"):   # -T's spelling differs by release
            both, one, more = f"{word} {a}\n{word} {b}\n", f"{word} {a}\n", f"{word} {a}\n{word} {b}\n{word} /x\n"
            only, among = pk.offered_script(types, only=True), pk.offered_script(types, only=False)
            for name, script, sshd, ok in (("only", only, both, True), ("only", only, one, False),
                                           ("only", only, more, False), ("only", only, "", False),
                                           ("among", among, both, True), ("among", among, more, True),
                                           ("among", among, one, False), ("among", among, "", False)):
                with self.subTest(name, sshd=sshd):
                    p = self.sh(script, sshd)
                    self.assertEqual(p.returncode == 0, ok, p.stderr)
                    if not ok:
                        self.assertIn("sshd's host keys are", p.stderr)

    def test_sshds_algorithms_must_have_each_type(self):
        self.make("ecdsa-p384")
        script = pk.offered_script(("ecdsa-p384",), only=True)
        conf = f"HostKey {self.d}/ssh_host_ecdsa_key\n"
        self.assertEqual(self.sh(script, conf).returncode, 0)
        p = self.sh(script, conf, algs="ssh-ed25519,ecdsa-sha2-nistp384-cert-v01@openssh.com")
        self.assertEqual(p.returncode, 1)
        self.assertIn("sshd's HostKeyAlgorithms has no ecdsa-sha2-nistp384", p.stderr)

    def test_a_key_the_guests_openssh_cant_read_fails(self):
        self.make("ed25519")
        bad = os.path.join(self.d, "ssh_host_mldsa87_p384_key")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("a type this OpenSSH doesn't have\n")
        os.chmod(bad, 0o600)   # else ssh-keygen refuses it for its mode, unread
        files = [f"{self.d}/{pk.KEY_TYPES[t].file}" for t in ("ed25519", "mldsa87-p384")]
        p = self.sh(pk.offered_script(("ed25519", "mldsa87-p384"), only=True), "".join(f"hostkey {f}\n" for f in files))
        self.assertNotEqual(p.returncode, 0, "though sshd is set to it")
        self.assertIn(bad, p.stderr)
        self.assertNotIn("permissions", p.stderr.lower())


if __name__ == "__main__":
    unittest.main()
