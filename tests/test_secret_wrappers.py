"""The reference secret-source wrappers (examples/secret-sources/) against stubs of their providers' CLIs
(tests/fixtures/op.py and aws.py): each run through `pvebakery secret-source test`, as a site checks one, so its
checks of the output (UTF-8, the cap, the newline warning, the exit's class, the timeout) run too, and run directly
where the value itself must be compared. The sources are set as pvebakery.yaml's are once loaded: the config's own
checks of a source are test_secret_sources.py's.

Each wrapper: success, a field of a JSON value (1Password's own field, for op), not found, throttled, unreachable, a
hang (ended by the source's timeout, never a sleep race), too much output, and a newline in the value, left in.
Run: tests/run.sh tests/test_secret_wrappers.py"""
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import pk

WRAPPERS = os.path.join(bakery.REPO, "examples", "secret-sources")
OP_STUB = os.path.join(bakery.FIXTURES, "op.py")
AWS_STUB = os.path.join(bakery.FIXTURES, "aws.py")
# The stubs' own: their docstrings say which ref gives which
VALUE = "correct-horse-battery-staple"
USERNAME = "web-admin"
OP_TOKEN = "example-service-account-token"


class WrapperCases:
    """The cases every wrapper passes. A subclass sets REFS (case: ref) and source() (the spec), and adds its own."""

    REFS = {}

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def use(self, timeout=10):
        """Make the wrapper's spec pvebakery.yaml's source "src"; return the spec."""
        spec = dict(self.source(), type="command", timeout=timeout)
        bakery.patch(self, "SECRET_SOURCES", {"src": spec})
        return spec

    def tried(self, case, timeout=10):
        """pvebakery secret-source test src <the case's ref>: (exit status, the terminal's text, the journal's)."""
        self.use(timeout)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pk.module("secretsrc").syslog, "syslog") as sl, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = pk.main(["secret-source", "test", "src", self.REFS[case]])
        text, journal = out.getvalue() + err.getvalue(), "\n".join(c.args[1] for c in sl.call_args_list)
        for where in (text, journal):
            self.assertNotIn(VALUE, where, "the value is never shown or logged")
        return rc, text, journal

    def direct(self, case):
        """The wrapper run as the source runner runs it (its argv, the fixed environment plus env, in /): the
        CompletedProcess, stdout as bytes."""
        spec = self.use()
        argv = [self.REFS[case] if a == "{ref}" else a for a in spec["argv"]]
        return subprocess.run(argv, env=dict(pk.SOURCE_ENV, **spec["env"]), cwd="/", stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, check=False)

    def assert_ok(self, case, value):
        rc, text, _ = self.tried(case)
        self.assertEqual(rc, 0, text)
        self.assertIn("ok in ", text)
        self.assertIn(f"a value of {len(value.encode())} bytes, UTF-8, not shown", text)
        p = self.direct(case)
        self.assertEqual((p.returncode, p.stdout), (0, value.encode()), p.stderr)

    def assert_fails(self, case, rc, why):
        got, text, journal = self.tried(case)
        self.assertEqual(got, rc, text)
        self.assertIn("temporary failure" if rc == 75 else "permanent failure", text)
        self.assertIn(why, text + journal)
        return journal

    def test_the_value_exactly_with_no_newline_added(self):
        self.assert_ok("ok", VALUE)

    def test_a_field(self):
        self.assert_ok("field", USERNAME)

    def test_not_found_is_permanent(self):
        self.assert_fails("missing", 1, "exit 1")

    def test_throttled_is_temporary(self):
        self.assert_fails("busy", 75, "exit 75")

    def test_unreachable_is_temporary(self):
        self.assert_fails("offline", 75, "exit 75")

    def test_a_hang_ends_at_the_sources_timeout(self):
        rc, text, _ = self.tried("hang", timeout=1)
        self.assertEqual(rc, 75, text)
        self.assertIn("no answer in 1 s", text)

    def test_too_much_output_is_refused_not_cut_short(self):
        self.assert_fails("huge", 1, "more than 60 KiB")

    def test_a_newline_in_the_value_is_left_in(self):
        rc, text, _ = self.tried("trailing")
        self.assertEqual(rc, 0, text)
        self.assertIn("warning: the value ends in a newline", text)
        p = self.direct("trailing")
        self.assertEqual((p.returncode, p.stdout), (0, (VALUE + "\n").encode()), p.stderr)


class OnePassword(WrapperCases, unittest.TestCase):
    """pvebakery-op.sh: op read through a service account whose token is in a root-only file."""

    REFS = {"ok": "op://example-vault/web/password", "field": "op://example-vault/web/username",
            "missing": "op://example-vault/gone/password", "busy": "op://example-vault/busy/password",
            "offline": "op://example-vault/offline/password", "hang": "op://example-vault/hang/password",
            "huge": "op://example-vault/huge/password", "trailing": "op://example-vault/trailing/password"}

    def setUp(self):
        super().setUp()
        self.token = os.path.join(self.d, "op-token")
        with open(self.token, "w", encoding="utf-8") as f:
            f.write(OP_TOKEN + "\n")
        os.chmod(self.token, 0o600)

    cli = OP_STUB

    def source(self):
        return {"argv": [os.path.join(WRAPPERS, "pvebakery-op.sh"), "{ref}"],
                "env": {"PVEBAKERY_OP_TOKEN_FILE": self.token, "PVEBAKERY_OP_CLI": self.cli}}

    def test_not_found_is_permanent(self):
        journal = self.assert_fails("missing", 1, "exit 1")
        self.assertIn("\"gone\" isn't an item in the \"example-vault\" vault", journal, "op's stderr, in the journal")

    def test_a_quoted_name_never_makes_it_temporary(self):
        self.REFS = dict(self.REFS, named="op://example-vault/timeout-settings/password")
        self.assertIn("timeout-settings", self.assert_fails("named", 1, "exit 1"))

    def test_a_name_in_single_quotes_never_makes_it_temporary(self):
        self.REFS = dict(self.REFS, sq="op://example-vault/sq-timeout-settings/password")
        self.assertIn("sq-timeout-settings", self.assert_fails("sq", 1, "exit 1"))

    def test_contractions_never_hide_a_temporary_word(self):
        self.REFS = dict(self.REFS, flaky="op://example-vault/flaky/password")
        self.assertIn("timed out", self.assert_fails("flaky", 75, "exit 75"))

    def test_the_ref_unquoted_never_makes_it_temporary(self):
        self.REFS = dict(self.REFS, bare="op://example-vault/bare-timeout-settings/password")
        self.assertIn("bare-timeout-settings", self.assert_fails("bare", 1, "exit 1"))

    def test_no_token_file_is_permanent_and_op_isnt_run(self):
        self.cli = os.path.join(self.d, "no-op")   # run, it would say so
        os.remove(self.token)
        journal = self.assert_fails("ok", 1, "exit 1")
        self.assertIn("can't read the token file", journal)
        self.assertNotIn("no-op", journal, "op never run")
        with open(self.token, "w", encoding="utf-8"):
            pass
        journal = self.assert_fails("ok", 1, "exit 1")
        self.assertIn("is empty", journal)
        self.assertNotIn("no-op", journal, "op never run")

    def test_a_wrong_token_is_permanent(self):
        with open(self.token, "w", encoding="utf-8") as f:
            f.write("example-other-account-token")
        self.assertIn("authorization", self.assert_fails("ok", 1, "exit 1"))


class AwsCases(WrapperCases):
    """pvebakery-aws.py, either service: the region and profile passed through to the CLI."""

    SERVICE = None
    cli = AWS_STUB

    def source(self):
        return {"argv": [os.path.join(WRAPPERS, "pvebakery-aws.py"), self.SERVICE, "--region", "eu-west-1",
                         "--profile", "pvebakery", "{ref}"],
                "env": {"PVEBAKERY_AWS_CLI": self.cli}}

    def test_a_non_string_field_is_its_json(self):
        self.REFS = dict(self.REFS, port=self.REFS["field"].replace("#username", "#port"))
        self.assert_ok("port", "5432")

    def test_a_missing_key_or_a_value_thats_not_json_is_permanent_and_never_quoted(self):
        self.REFS = dict(self.REFS, nokey=self.REFS["field"].replace("#username", "#nope"),
                         notjson=self.REFS["ok"] + "#password", empty=self.REFS["ok"] + "#")
        self.assertIn("not a JSON object with the key nope", self.assert_fails("nokey", 1, "exit 1"))
        self.assertIn("not a JSON object with the key password", self.assert_fails("notjson", 1, "exit 1"))
        self.assertIn("a name, then optionally # and a JSON key", self.assert_fails("empty", 1, "exit 1"))

    def test_a_name_in_the_message_never_makes_it_temporary(self):
        # The stub quotes the name in its access-denied text: a temporary code in it mustn't count.
        self.REFS = dict(self.REFS, named=self.REFS["missing"].replace("missing", "denied/ThrottlingException"))
        self.assertIn("denied/ThrottlingException", self.assert_fails("named", 1, "exit 1"))

    def test_a_keyed_value_that_isnt_utf8_says_so(self):
        self.REFS = dict(self.REFS, surrogate=self.REFS["missing"].replace("missing", "surrogate") + "#bad")
        self.assertIn("a value that can't be written as UTF-8", self.assert_fails("surrogate", 1, "exit 1"))

    def test_no_credentials_while_roles_anywhere_is_unreachable_is_temporary(self):
        self.REFS = dict(self.REFS, nocreds=self.REFS["missing"].replace("missing", "nocreds"))
        self.assertIn("custom-process", self.assert_fails("nocreds", 75, "exit 75"))

    def test_a_cli_that_isnt_there_is_permanent(self):
        self.cli = os.path.join(self.d, "no-aws")
        self.assertIn("can't run", self.assert_fails("ok", 1, "exit 1"))

    def test_access_denied_is_permanent(self):
        self.REFS = dict(self.REFS, denied=self.REFS["missing"].replace("missing", "denied"))
        self.assertIn("AccessDeniedException", self.assert_fails("denied", 1, "exit 1"))


class AwsSecretsManager(AwsCases, unittest.TestCase):
    SERVICE = "secretsmanager"
    REFS = {"ok": "example/plain", "field": "example/db#username", "missing": "example/missing",
            "busy": "example/busy", "offline": "example/offline", "hang": "example/hang", "huge": "example/huge",
            "trailing": "example/trailing"}

    def test_not_found_is_permanent(self):
        self.assertIn("ResourceNotFoundException", self.assert_fails("missing", 1, "exit 1"))

    def test_an_arn_and_a_binary_secret(self):
        arn = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:example/{}-AbCdEf"
        self.REFS = dict(self.REFS, binary="example/binary", binkey="example/binary#password",
                         arn=arn.format("plain"), arnkey=arn.format("db") + "#username")
        self.assertIn("a binary secret: store it as base64 text", self.assert_fails("binary", 1, "exit 1"))
        self.assertIn("a binary secret", self.assert_fails("binkey", 1, "exit 1"))
        self.assert_ok("arn", VALUE)
        self.assert_ok("arnkey", USERNAME)

    def test_the_call_wrong(self):
        self.SERVICE = "kms"
        self.assertIn("usage: pvebakery-aws secretsmanager|ssm", self.assert_fails("ok", 1, "exit 1"))


class AwsParameterStore(AwsCases, unittest.TestCase):
    SERVICE = "ssm"
    REFS = {"ok": "/example/plain", "field": "/example/db#username", "missing": "/example/missing",
            "busy": "/example/busy", "offline": "/example/offline", "hang": "/example/hang", "huge": "/example/huge",
            "trailing": "/example/trailing"}

    def test_not_found_is_permanent(self):
        self.assertIn("ParameterNotFound", self.assert_fails("missing", 1, "exit 1"))


class OpCheck(unittest.TestCase):
    """pvebakery-op-check.py: the setup checked as a site runs it on a node, against the op stub. It never prints the
    token or a value, and its throwaway config directory is gone afterwards."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.token = os.path.join(self.d, "op-token")
        with open(self.token, "w", encoding="utf-8") as f:
            f.write(OP_TOKEN + "\n")
        self.log = os.path.join(self.d, "calls")

    def check(self, *args, vaults=1, cli=OP_STUB, **extra):
        """(exit status, stdout and stderr together); extra: more of the caller's environment."""
        env = dict(os.environ, **extra, PVEBAKERY_OP_TOKEN_FILE=self.token, PVEBAKERY_OP_CLI=cli, STUB_OP_LOG=self.log,
                   STUB_OP_VAULTS=str(vaults))
        p = subprocess.run([os.path.join(WRAPPERS, "pvebakery-op-check.py"), *args], env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
        text = p.stdout + p.stderr
        for secret in (VALUE, USERNAME, OP_TOKEN):
            self.assertNotIn(secret, text, "never the token or a value")
        return p.returncode, text

    def configs(self):
        with open(self.log, encoding="utf-8") as f:
            return set(f.read().split())

    def test_all_ok(self):
        rc, text = self.check("--item", "web", "--vault", "example-vault", "op://example-vault/web/password")
        self.assertEqual(rc, 0, text)
        self.assertIn("ok    op 2.42.0", text)
        self.assertIn("the token reads one vault: example-vault (vaultid0)", text)
        self.assertIn("959", text, "the rate limits shown")
        self.assertIn("password  CONCEALED  op://vaultid0/itemid/password", text)
        self.assertIn("username  STRING  op://vaultid0/itemid/fieldid", text)
        self.assertIn(f"op://example-vault/web/password: {len(VALUE)} bytes, UTF-8, not shown", text)

    def test_the_config_directory_is_a_throwaway_one_removed_afterwards(self):
        self.check("op://example-vault/web/password")
        dirs = self.configs()
        self.assertEqual(len(dirs), 1, dirs)
        d = dirs.pop()
        self.assertIn("pvebakery-op-check.", d)
        self.assertFalse(os.path.exists(d), "removed")

    def test_more_than_one_vault_warns_but_passes(self):
        rc, text = self.check(vaults=2)
        self.assertEqual(rc, 0, text)
        self.assertIn("WARN  the token reads 2 vaults", text)
        self.assertIn("readable by root on any node", text)

    def test_no_vault_fails(self):
        rc, text = self.check(vaults=0)
        self.assertEqual(rc, 1, text)
        self.assertIn("reads no vault", text)

    def test_a_bad_ref_fails_and_the_others_are_still_checked(self):
        rc, text = self.check("op://example-vault/gone/password", "op://example-vault/web/username")
        self.assertEqual(rc, 1, text)
        self.assertIn("FAIL  op://example-vault/gone/password", text)
        self.assertIn("isn't an item", text, "op's reason")
        self.assertIn(f"op://example-vault/web/username: {len(USERNAME)} bytes", text)

    def test_over_the_cap_and_a_trailing_newline(self):
        rc, text = self.check("op://example-vault/huge/password", "op://example-vault/trailing/password")
        self.assertEqual(rc, 1, text)
        self.assertIn("over pvebakery's 61440-byte cap", text)
        self.assertIn("ends in a newline", text)

    def test_a_wrong_token_fails_at_the_vault_list(self):
        with open(self.token, "w", encoding="utf-8") as f:
            f.write("example-other-account-token")
        rc, text = self.check("op://example-vault/web/password")
        self.assertEqual(rc, 1, text)
        self.assertIn("can't list its vaults", text)
        self.assertNotIn("bytes", text, "no read tried")

    def test_no_token_file_and_no_op(self):
        os.remove(self.token)
        rc, text = self.check()
        self.assertEqual(rc, 1, text)
        self.assertIn("can't read the token file", text)
        self.assertFalse(os.path.exists(self.log), "op never run")
        with open(self.token, "w", encoding="utf-8") as f:
            f.write(OP_TOKEN)
        rc, text = self.check(cli=os.path.join(self.d, "no-op"))
        self.assertEqual(rc, 1, text)
        self.assertIn("not found (install op", text)

    def test_other_op_settings_in_the_callers_environment_never_reach_op(self):
        rc, text = self.check("op://example-vault/web/password", OP_CONNECT_HOST="http://connect.example",
                              OP_CONNECT_TOKEN="example-connect-token", OP_ACCOUNT="example.1password.com")
        self.assertEqual(rc, 0, text)
        self.assertNotIn("signed in some other way", text)

    def test_a_stray_space_fails_as_it_would_in_the_wrapper(self):
        with open(self.token, "w", encoding="utf-8") as f:
            f.write(OP_TOKEN + " \n")   # only the newline goes, as $(cat) drops it
        rc, text = self.check()
        self.assertEqual(rc, 1, text)
        self.assertIn("can't list its vaults", text)

    def test_item_and_vault_go_together(self):
        rc, text = self.check("--item", "web")
        self.assertEqual(rc, 2, text)
        self.assertIn("--item and --vault go together", text)


if __name__ == "__main__":
    unittest.main()
