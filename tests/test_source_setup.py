"""Setting up a secret source (sourcesetup): `pvebakery secret-source set-credential` (root-only, atomic, only under the
sources directory, from a prompt or stdin, the value never in its output) and `pvebakery secret-source check` (the
provider's CLI and version, the credential file, a test ref), on this node and, over the stub cluster's SSH, on the
others. The 1Password source is the reference wrapper (examples/secret-sources/pvebakery-op.sh) on the op stub
(tests/fixtures/op.py), as test_secret_wrappers.py runs it. Run: tests/run.sh tests/test_source_setup.py"""
import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import pk
from stubpve import Stub

WRAPPERS = os.path.join(bakery.REPO, "examples", "secret-sources")
OP_STUB = os.path.join(bakery.FIXTURES, "op.py")
OP_TOKEN = "example-service-account-token"   # the stub's token (tests/fixtures/op.py)
VALUE = "correct-horse-battery-staple"        # the stub's value for op://example-vault/web/password
SECRET = "s3t-cr3dential-n0t-shown"           # a credential set-credential writes, looked for in its output


def run(argv, stdin=b"", tty=False, getpass=None):
    """pk.main(<argv>): (exit status, stdout and stderr), stdin <stdin> (or a terminal, its prompt answered by
    <getpass>)."""
    out, err = io.StringIO(), io.StringIO()
    inp = mock.Mock(isatty=lambda: tty, buffer=io.BytesIO(stdin))
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", inp), \
            mock.patch.object(pk.module("secretsrc").syslog, "syslog"), \
            mock.patch("getpass.getpass", getpass or (lambda prompt: "")):
        rc = pk.main(argv)
    return rc, out.getvalue() + err.getvalue()


class SetCredential(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.dir = os.path.join(self.d, "priv", "sources")
        bakery.patch(self, "SOURCES_DIR", self.dir)
        bakery.patch(self, "is_root", lambda: True, "sourcesetup")
        self.token = os.path.join(self.dir, "op-token")
        bakery.patch(self, "SECRET_SOURCES", {
            "op": {"type": "command", "argv": ["/usr/local/sbin/pvebakery-op", "{ref}"]},
            "op-other": {"type": "command", "argv": ["/usr/local/sbin/pvebakery-op", "{ref}"],
                         "env": {"PVEBAKERY_OP_TOKEN_FILE": os.path.join(self.dir, "other-token")}},
            "aws-prod": {"type": "command", "argv": ["/usr/local/sbin/pvebakery-aws", "ssm", "{ref}"]},
            "op-elsewhere": {"type": "command", "argv": ["/usr/local/sbin/pvebakery-op", "{ref}"],
                             "env": {"PVEBAKERY_OP_TOKEN_FILE": "/root/op-token"}}})

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def leftovers(self):
        return sorted(f for f in os.listdir(os.path.dirname(self.token)) if f.endswith(".new"))

    def test_from_stdin_root_only_and_never_shown(self):
        rc, out = run(["secret-source", "set-credential", "op"], stdin=SECRET.encode() + b"\n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.token), SECRET.encode(), "a one-line value loses its newline")
        self.assertEqual(stat.S_IMODE(os.stat(self.token).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700, "its directory made root-only")
        self.assertNotIn(SECRET, out)
        self.assertIn(f"credential written to {self.token}", out)
        self.assertEqual(self.leftovers(), [])

    def test_from_a_prompt(self):
        prompts = []
        rc, out = run(["secret-source", "set-credential", "op"], tty=True,
                      getpass=lambda prompt: prompts.append(prompt) or SECRET)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.token), SECRET.encode())
        self.assertEqual(len(prompts), 1)
        self.assertIn("not shown", prompts[0])
        self.assertNotIn(SECRET, out + prompts[0])

    def test_several_lines_kept_as_they_are(self):
        dashes = b"-" * 5   # not written out: the site-data scan takes a PEM line for key material
        pem = dashes + b"BEGIN PRIVATE KEY" + dashes + b"\nAAAA\n" + dashes + b"END PRIVATE KEY" + dashes + b"\n"
        rc, out = run(["secret-source", "set-credential", "aws-prod", "--file", "aws/node.key"], stdin=pem)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(os.path.join(self.dir, "aws", "node.key")), pem)

    def test_the_file_it_writes(self):
        rc, out = run(["secret-source", "set-credential", "op-other"], stdin=SECRET.encode())
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(os.path.join(self.dir, "other-token")), SECRET.encode(),
                         "its PVEBAKERY_OP_TOKEN_FILE")
        bakery.patch(self, "SECRET_SOURCES", {})
        rc, out = run(["secret-source", "set-credential", "op"], stdin=SECRET.encode())
        self.assertEqual(rc, 0, "op before it's in pvebakery.yaml: the default token file")
        self.assertTrue(os.path.isfile(self.token))

    def test_wrong_calls_write_nothing(self):
        for argv, why in ((["aws-prod"], "name it with --file"),
                          (["nope"], "not in pvebakery.yaml's secrets.sources, and not op"),
                          (["op", "--file", "../escape"], "not in"),
                          (["op", "--file", "/etc/passwd"], "not in"),
                          (["op-elsewhere"], "isn't in")):
            with self.subTest(argv=argv):
                rc, out = run(["secret-source", "set-credential", *argv], stdin=SECRET.encode())
                self.assertEqual(rc, 2, out)
                self.assertIn(why, out)
                self.assertFalse(os.path.exists(self.dir), "nothing written")
        asked = []
        rc, out = run(["secret-source", "set-credential", "aws-prod", "--file", "aws/node.key"], tty=True,
                      getpass=lambda prompt: asked.append(prompt) or SECRET)
        self.assertEqual((rc, asked), (2, []), "--file never prompts: a pasted key's other lines would reach the shell")
        self.assertIn("--file aws/node.key < FILE", out)
        self.assertFalse(os.path.exists(self.dir))
        bakery.patch(self, "is_root", lambda: False, "sourcesetup")
        rc, out = run(["secret-source", "set-credential", "op"], stdin=SECRET.encode())
        self.assertEqual(rc, 2)
        self.assertIn("as root", out)

    def test_nothing_given_or_a_failed_write_leaves_the_old_one(self):
        self.assertEqual(run(["secret-source", "set-credential", "op"], stdin=b"old-token")[0], 0)
        for stdin in (b"", b"\n"):
            rc, out = run(["secret-source", "set-credential", "op"], stdin=stdin)
            self.assertEqual(rc, 1, out)
            self.assertIn("nothing given", out)
        rc, out = run(["secret-source", "set-credential", "op"], tty=True, getpass=mock.Mock(side_effect=EOFError))
        self.assertEqual(rc, 1, "a cancelled prompt")
        with mock.patch.object(pk.module("sourcesetup").os, "replace", side_effect=OSError(5, "I/O error")):
            rc, out = run(["secret-source", "set-credential", "op"], stdin=SECRET.encode())
        self.assertEqual(rc, 1, out)
        self.assertIn("not written (I/O error): left as it was", out)
        self.assertNotIn(SECRET, out)
        self.assertEqual(self.read(self.token), b"old-token", "the old credential, whole")
        self.assertEqual(self.leftovers(), [], "the file beside it removed")

    def test_atomic_a_new_file_renamed_over_the_old(self):
        self.assertEqual(run(["secret-source", "set-credential", "op"], stdin=b"old-token")[0], 0)
        before = os.stat(self.token).st_ino
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((os.path.dirname(src), self.read(src), self.read(dst)))
            real(src, dst)
        with mock.patch.object(pk.module("sourcesetup").os, "replace", replace):
            rc, out = run(["secret-source", "set-credential", "op"], stdin=SECRET.encode())
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen, [(self.dir, SECRET.encode(), b"old-token")], "whole, beside it, then renamed over")
        self.assertNotEqual(os.stat(self.token).st_ino, before)

    def test_too_much(self):
        rc, out = run(["secret-source", "set-credential", "op"], stdin=b"x" * (64 * 1024 + 1))
        self.assertEqual(rc, 1)
        self.assertIn("more than 64 KiB", out)
        self.assertFalse(os.path.exists(self.token))


class CheckBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.token = os.path.join(self.d, "op-token")
        with open(self.token, "w", encoding="utf-8") as f:
            f.write(OP_TOKEN + "\n")
        os.chmod(self.token, 0o600)
        bakery.patch(self, "is_root", lambda: True, "sourcesetup")
        self.source()

    def source(self, cli=OP_STUB, token=None):
        spec = {"type": "command", "timeout": 10, "argv": [os.path.join(WRAPPERS, "pvebakery-op.sh"), "{ref}"],
                "env": {"PVEBAKERY_OP_TOKEN_FILE": token or self.token, "PVEBAKERY_OP_CLI": cli}}
        bakery.patch(self, "SECRET_SOURCES", {"op": spec})
        return spec


class CheckHere(CheckBase):
    """secret-source check on this node (--this-node, what every node is asked): the four cases the issue names."""

    def check(self, *argv):
        rc, out = run(["secret-source", "check", "--this-node", *argv])
        self.assertNotIn(VALUE, out, "never a value")
        self.assertNotIn(OP_TOKEN, out, "never the credential")
        return rc, out

    def test_cli_present_credential_readable_ref_reads(self):
        rc, out = self.check("--ref", "op=op://example-vault/web/password")
        self.assertEqual(rc, 0, out)
        self.assertIn("op (op): ok", out)
        self.assertIn(f"cli         op 2.42.0 ({OP_STUB})", out)
        self.assertIn(f"credential  {self.token}: readable, not empty (not shown)", out)
        self.assertRegex(out, r"ref         ok: secret source op, ref op://example-vault/web/password: ok in .* a "
                              r"value of 28 bytes, UTF-8, not shown")

    def test_no_ref_reads_nothing(self):
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("ref         not tried: give --ref SOURCE=REF", out)

    def test_cli_missing(self):
        self.source(cli=os.path.join(self.d, "no-op"))
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("op (op): PROBLEM", out)
        self.assertIn(f"cli         op: {os.path.join(self.d, 'no-op')} not found", out)

    def test_credential_unreadable(self):
        for make, why in ((None, "not there"), ("", "empty"), ("dir", "not a file")):
            with self.subTest(why=why):
                path = os.path.join(self.d, f"token-{why.replace(' ', '-')}")
                if make == "dir":
                    os.mkdir(path)
                elif make is not None:
                    open(path, "w", encoding="utf-8").close()
                self.source(token=path)
                rc, out = self.check()
                self.assertEqual(rc, 1, out)
                self.assertIn(f"credential  {path}: {why}", out)

    def test_ref_fails(self):
        rc, out = self.check("--ref", "op=op://example-vault/missing/password")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"ref         permanent: secret source op, ref op://example-vault/missing/password: "
                              r"permanent failure after .*: exit 1")
        rc, out = self.check("--ref", "op=op://example-vault/busy/password")
        self.assertEqual(rc, 1, out)
        self.assertIn("ref         temporary:", out)

    def test_json_for_the_node_asking(self):
        rc, out = self.check("--json", "--ref", "op=op://example-vault/web/password")
        self.assertEqual(rc, 0, out)
        got = json.loads(out)
        self.assertEqual([(s["source"], s["provider"], s["ok"]) for s in got], [("op", "op", True)])

    def test_wrong_calls(self):
        for argv, why in ((["nope"], "not in pvebakery.yaml's secrets.sources"),
                          (["--ref", "op"], "SOURCE=REF"),
                          (["--ref", "other=x", "op"], "SOURCE=REF, for a source being checked")):
            with self.subTest(argv=argv):
                rc, out = self.check(*argv)
                self.assertEqual(rc, 2, out)
                self.assertIn(why, out)
        spec = self.source()
        bakery.patch(self, "SECRET_SOURCES", {"op": dict(spec, argv=[*spec["argv"], "{guest}"])})
        rc, out = self.check("--ref", "op=op://example-vault/web/password")
        self.assertEqual(rc, 2, "a ref it can't read without --guest isn't a pass")
        self.assertIn("give --guest", out)
        bakery.patch(self, "is_root", lambda: False, "sourcesetup")
        self.assertEqual(self.check()[0], 2)

    def test_a_command_sources_credential_files(self):
        """Another command: only an env value with a credential's name and one absolute path is taken for a file."""
        cmd = os.path.join(self.d, "my-source")
        with open(cmd, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(cmd, 0o755)
        bakery.patch(self, "SECRET_SOURCES", {"mine": {"type": "command", "argv": [cmd, "{ref}"], "env": {
            "MY_TOKEN_FILE": self.token, "GNUPGHOME": "/nonexistent/.gnupg", "LIB_DIRS": "/a:/b"}}})
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"credential  {self.token}: readable", out)
        self.assertNotIn("gnupg", out)
        self.assertNotIn("/a:/b", out)


class AwsCheck(CheckBase):
    """An AWS source: the CLI, and each file and helper its config's credential_process names."""

    def test_credential_process_paths_and_helper(self):
        helper = os.path.join(self.d, "aws_signing_helper")
        with open(helper, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 1.4.0\n")
        os.chmod(helper, 0o755)
        cert, key, conf = (os.path.join(self.d, n) for n in ("node.pem", "node.key", "config"))
        for p in (cert, key):
            with open(p, "w", encoding="utf-8") as f:
                f.write("x\n")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(f"[profile pvebakery]\ncredential_process = {helper} credential-process --certificate {cert} "
                    f"--private-key {key} --trust-anchor-arn arn:x\n")
        os.remove(key)
        bakery.patch(self, "SECRET_SOURCES", {"aws": {
            "type": "command", "argv": [os.path.join(WRAPPERS, "pvebakery-aws.py"), "ssm", "{ref}"],
            "env": {"AWS_CONFIG_FILE": conf, "PVEBAKERY_AWS_CLI": os.path.join(bakery.FIXTURES, "aws.py")}}})
        rc, out = run(["secret-source", "check", "--this-node"])
        self.assertEqual(rc, 1, out)
        self.assertIn("aws (aws): PROBLEM", out)
        self.assertIn(f"cli         aws_signing_helper 1.4.0 ({helper})", out)
        self.assertIn(f"credential  {conf}: readable", out)
        self.assertIn(f"credential  {cert}: readable", out)
        self.assertIn(f"credential  {key}: not there", out)

    def test_another_credential_process_is_never_run(self):
        """A credential_process of the site's own prints the credentials whatever it's asked: only looked for."""
        ran = os.path.join(self.d, "ran")
        own = os.path.join(self.d, "my-creds")
        with open(own, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\ntouch {ran}\necho \'{{"SecretAccessKey": "{SECRET}"}}\'\n')
        os.chmod(own, 0o755)
        conf = os.path.join(self.d, "config")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(f"[profile pvebakery]\ncredential_process = {own} --profile x\n")
        bakery.patch(self, "SECRET_SOURCES", {"aws": {
            "type": "command", "argv": [os.path.join(WRAPPERS, "pvebakery-aws.py"), "ssm", "{ref}"],
            "env": {"AWS_CONFIG_FILE": conf, "PVEBAKERY_AWS_CLI": os.path.join(bakery.FIXTURES, "aws.py")}}})
        rc, out = run(["secret-source", "check", "--this-node"])
        self.assertIn(f"cli         my-creds (credential_process: not run) ({own})", out)
        self.assertNotIn(SECRET, out)
        self.assertFalse(os.path.exists(ran), "never run")


@unittest.skipUnless(os.geteuid() == 0, "the other node's pvebakery checks for root itself (CI runs as root)")
class CheckCluster(CheckBase):
    """secret-source check from node1: node2 over the stub's SSH (this machine, its own pvebakery process), node3
    offline, node4 unreachable."""

    def setUp(self):
        super().setUp()
        self.stub = Stub.for_test(self, kind="cluster", state={
            "nodes": {"node1": "online", "node2": "online", "node3": "offline", "node4": "online"}, "files": {}})
        self.ssh = os.path.join(self.d, "ssh")
        with open(self.ssh, "w", encoding="utf-8") as f:
            f.write('#!/usr/bin/env bash\nfor a; do [[ $a == root@node4 ]] && { echo "unreachable" >&2; exit 255; }; '
                    f'done\nexec {self.stub.path("local-ssh")} "$@"\n')
        os.chmod(self.ssh, 0o755)
        self.stub.activate(self)
        self.conf = os.path.join(self.d, "site.yaml")
        self.write_conf(OP_STUB)
        env = mock.patch.dict(os.environ, {"PVEBAKERY_NODE": "node1", "PVEBAKERY_CONFIG": self.conf})
        env.start()
        self.addCleanup(env.stop)
        bakery.patch(self, "SSH", self.ssh)
        bakery.patch(self, "PVEBAKERY", os.path.join(bakery.REPO, "bin", "pvebakery"))
        bakery.patch(self, "CONFIG_FILE", self.conf)
        bakery.patch(self, "RUNNER_NODE", None)
        self.stub.in_process(self, pk)

    def write_conf(self, cli):
        """node2's pvebakery reads the source from this file (node1's is patched: self.source)."""
        with open(self.conf, "w", encoding="utf-8") as f:
            f.write(f"secrets:\n  sources:\n    op:\n      type: command\n      timeout: 10\n"
                    f"      argv: [{os.path.join(WRAPPERS, 'pvebakery-op.sh')}, '{{ref}}']\n"
                    f"      env: {{PVEBAKERY_OP_TOKEN_FILE: {self.token}, PVEBAKERY_OP_CLI: {cli}}}\n")

    def test_every_node_that_can_be_the_runner(self):
        rc, out = run(["secret-source", "check", "--ref", "op=op://example-vault/web/password"])
        self.assertNotIn(VALUE, out)
        self.assertNotIn(OP_TOKEN, out)
        self.assertEqual(rc, 1, out)
        self.assertIn("any node can be the runner", out)
        self.assertIn("== node1 (this node)\n  op (op): ok", out)
        self.assertIn("== node2\n  op (op): ok", out, "read over SSH, by its own pvebakery")
        self.assertEqual(out.count("ref         ok: secret source op"), 2)
        self.assertIn("== node3\n  offline: not checked", out)
        self.assertIn("== node4\n  not checked: unreachable", out)
        self.assertIn("PROBLEMS on node4", out)

    def test_a_problem_on_another_node(self):
        self.write_conf(os.path.join(self.d, "no-op"))   # node2's op isn't there
        rc, out = run(["secret-source", "check"])
        self.assertEqual(rc, 1, out)
        self.assertIn("== node1 (this node)\n  op (op): ok", out)
        self.assertIn("== node2\n  op (op): PROBLEM", out)
        self.assertIn("PROBLEMS on node2, node4", out)

    def test_an_answer_of_another_shape(self):
        other = os.path.join(self.d, "other-pvebakery")
        with open(other, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\necho \'[{"name": "op"}]\'\n')
        os.chmod(other, 0o755)
        bakery.patch(self, "PVEBAKERY", other)
        rc, out = run(["secret-source", "check"])
        self.assertEqual(rc, 1, out)
        self.assertIn("== node2\n  not checked: an answer of another shape", out)

    def test_runner_node_alone(self):
        bakery.patch(self, "RUNNER_NODE", "node2")
        rc, out = run(["secret-source", "check"])
        self.assertEqual(rc, 0, out)
        self.assertIn("runner.node is node2", out)
        self.assertIn("== node2\n", out)
        self.assertNotIn("== node1", out)
        self.assertIn("every source fine on node2", out)


if __name__ == "__main__":
    unittest.main()
