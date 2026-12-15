"""Secret fingerprints and rotation by name (secretprints): the keyed record in guests.json and its key file,
secret_drift (changed, added, removed, no record, another key), a refresh by name that swaps for secret drift alone
(two-slots and same-identity VMs; a container's is in test_refresh_lxc), its summary text and metrics, the baseline
rule, and `pvebakery secrets status`. A fingerprint and the key never reach the journal, a notification or metrics.
Run: tests/run.sh tests/test_secret_rotation.py"""
import contextlib
import hashlib
import hmac
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import NOW, pk

VALUE, NEW = "s3cr3t-one", "s3cr3t-two"
IMG1 = "img-hello-1.0.0-1.qcow2"


class Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class KeyAndDrift(unittest.TestCase):
    """The key file, the fingerprint and key id as specified, and secret_drift's cases."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        bakery.patch(self, "FINGERPRINT_KEY", os.path.join(self.d, "sources", ".fingerprint-key"))
        self.lt = {"name": "app", "secrets": ["a", "b"]}

    def test_the_key_is_made_once_0600_and_32_bytes(self):
        self.assertIsNone(pk.fingerprint_key(make=False), "never made unless asked")
        key = pk.fingerprint_key()
        self.assertEqual(len(key), 32)
        self.assertEqual(os.stat(pk.FINGERPRINT_KEY).st_mode & 0o777, 0o600)
        self.assertEqual(pk.fingerprint_key(), key, "read back, not made again")

    def test_a_key_that_cant_be_made_or_is_the_wrong_size_is_none(self):
        blocker = os.path.join(self.d, "file")
        open(blocker, "w").close()
        with mock.patch.object(pk, "FINGERPRINT_KEY", os.path.join(blocker, "key")):   # read-only, as without quorum
            self.assertIsNone(pk.fingerprint_key())
            log = Log()
            self.assertEqual(pk.secret_record(self.lt, {"a": VALUE}, log), {})
            self.assertIn("app: secret fingerprints not recorded (the key can't be read or made); the next refresh "
                          "records them", log.lines)
        os.makedirs(os.path.dirname(pk.FINGERPRINT_KEY))
        with open(pk.FINGERPRINT_KEY, "wb") as f:
            f.write(b"short")
        self.assertIsNone(pk.fingerprint_key())

    def test_a_key_made_by_another_run_first_is_that_ones(self):
        theirs = os.urandom(32)
        real = os.open

        def raced(path, flags, mode=0o777):   # another run's O_EXCL create lands between our read and ours
            if path == pk.FINGERPRINT_KEY and flags & os.O_EXCL:
                with open(path, "wb") as f:
                    f.write(theirs)
            return real(path, flags, mode)
        with mock.patch.object(pk.module("secretprints").os, "open", side_effect=raced):
            self.assertEqual(pk.fingerprint_key(), theirs)

    def test_a_record_that_cant_be_made_is_its_type_only(self):
        log = Log()
        with mock.patch.object(pk, "fingerprint", side_effect=RuntimeError(VALUE)):
            self.assertEqual(pk.secret_record(self.lt, {"a": VALUE}, log), {})
        self.assertEqual(log.lines, ["app: secret fingerprints not recorded (RuntimeError); the next refresh records "
                                     "them"])

    def test_the_fingerprint_and_key_id_are_the_specified_hmacs(self):
        key = pk.fingerprint_key()
        rec = pk.secret_record(self.lt, {"a": VALUE}, Log())
        self.assertEqual(rec, {
            "secrets": {"a": hmac.new(key, f"app\0a\0{VALUE}".encode(), hashlib.sha256).hexdigest()},
            "secrets_key": hmac.new(key, b"pvebakery fingerprint key", hashlib.sha256).hexdigest()[:16]})
        self.assertNotEqual(pk.fingerprint(key, "other", "a", VALUE), rec["secrets"]["a"], "the template is in it")
        self.assertEqual(pk.secret_record(self.lt, {}, Log()), {}, "no secrets, no record")

    def test_secret_drift(self):
        key = pk.fingerprint_key()
        cur = pk.secret_record(self.lt, {"a": VALUE, "b": VALUE, "gone": VALUE}, Log())
        drift = pk.secret_drift
        self.assertEqual(drift(self.lt, cur, {"a": VALUE, "b": VALUE, "gone": VALUE}, key), [])
        self.assertEqual(drift(self.lt, cur, {"a": NEW, "b": VALUE, "c": VALUE}, key),
                         [("a", "changed"), ("c", "added"), ("gone", "removed")])
        self.assertEqual(drift(self.lt, {}, {"a": VALUE}, key), [("a", "unrecorded")], "no record: changed")
        self.assertEqual(drift(self.lt, {}, {}, key), [], "no secrets and no record: never drift")
        self.assertEqual(drift(self.lt, cur, {}, key), [(n, "removed") for n in ("a", "b", "gone")])
        self.assertEqual(drift(self.lt, dict(cur, secrets_key="0" * 16), {"a": VALUE}, key),
                         [("a", "rekeyed"), ("b", "removed"), ("gone", "removed")])
        self.assertEqual(drift(self.lt, cur, {"a": VALUE}, None)[0], ("a", "rekeyed"), "no key now: can't compare")
        self.assertEqual(pk.secret_drift_text([("a", "changed"), ("b", "removed"), ("c", "removed")]),
                         "secret a changed, secrets b, c removed")
        self.assertEqual(pk.secret_drift_text([("a", "unrecorded"), ("b", "rekeyed")]),
                         "secret a not recorded before, secret b recorded with another fingerprint key")

    def test_the_baseline_rule(self):
        log = Log()
        rec = pk.baseline_record(self.lt, {}, {"a": VALUE}, log)
        self.assertEqual(rec, pk.secret_record(self.lt, {"a": VALUE}, log), "no record: one is made, no swap")
        self.assertIsNone(pk.baseline_record(self.lt, rec, {"a": NEW}, log), "a record with this key: drift decides")
        self.assertEqual(pk.baseline_record(self.lt, dict(rec, secrets_key="0" * 16), {"a": VALUE}, log), rec,
                         "another key: a baseline, not a mass swap")
        self.assertIsNone(pk.baseline_record(self.lt, {}, {}, log))
        self.assertEqual(pk.baseline_text(["web", "app"]),
                         "fingerprints recorded for app, web: refresh them by name to be sure they match")


class RotationByName(bakery.RefreshBase):
    """A refresh by name of a guest on its target image swaps for secret drift alone."""

    def setUp(self):
        super().setUp()
        self.sec = os.path.join(self.d, "secrets")
        os.makedirs(self.sec)
        self.patch("SECRETS_DIR", self.sec)

    def secret(self, lt, value=VALUE, name="test-token"):
        with open(os.path.join(self.sec, name), "w", encoding="utf-8") as f:
            f.write(value)
        self.tree["launch-templates"][lt]["secrets"] = [name]

    def forced(self, name, rc=0):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(pk.refresh_all(self.tree, NOW, (name,), force=True), rc, out.getvalue())
        return out.getvalue()

    def edit_row(self, name, fn):
        g = self.guests()
        fn(g[name])
        pk.write_json(pk.GUESTS, g)

    def assert_nothing_leaks(self, out):
        """No value, fingerprint or key in the journal, the notifications or metrics."""
        with open(pk.FINGERPRINT_KEY, "rb") as f:
            key = f.read()
        prints = [p for row in self.guests().values() if isinstance(row, dict)
                  for p in (row.get("secrets") or {}).values()]
        try:
            with open(os.path.join(pk.LOGS, "metrics.jsonl"), encoding="utf-8") as f:
                metrics = f.read()
        except FileNotFoundError:
            metrics = ""
        said = out + "".join(t for _, t in self.posts) + metrics
        for x in [VALUE, NEW, key.hex(), *prints]:
            self.assertNotIn(x, said)

    def test_a_launch_records_keyed_fingerprints_with_active_and_image(self):
        self.enable("hello")
        self.secret("hello")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        row = self.guests()["hello"]
        self.assertEqual((row["active"], row["image"]), (9001, IMG1))
        key = pk.fingerprint_key(make=False)
        self.assertEqual(row["secrets"], {"test-token": pk.fingerprint(key, "hello", "test-token", VALUE)})
        self.assertEqual(row["secrets_key"], pk.key_id(key))
        self.assert_nothing_leaks(out)

    def test_a_template_with_no_secrets_records_nothing(self):
        self.enable("hello")
        self.run_it()
        self.assertNotIn("secrets", self.guests()["hello"])
        self.assertNotIn("secrets_key", self.guests()["hello"])
        self.assertFalse(os.path.exists(pk.FINGERPRINT_KEY), "no key made for nothing")

    def test_two_slots_unchanged_does_nothing_and_changed_swaps_into_the_other_slot(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        before, posts = len(self.calls()), len(self.posts)
        out = self.forced("hello")
        self.assertIn("hello: secrets test-token unchanged", out)
        self.assertIn("hello: up to date; no template drift and no secret changed, nothing to apply", out)
        self.assertIsNone(self.vm(9002))
        self.assertEqual(self.posts[posts:], [])
        self.assertNotIn("import-from", self.calls()[before:])
        self.secret("hello", NEW)
        out = self.forced("hello")
        self.assertIn("hello: secrets test-token changed", out)
        self.assertIn("hello: up to date, but secret test-token changed: swapped onto the same image to apply them "
                      "(asked for by name)", out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG1))
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], NEW)
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        key = pk.fingerprint_key(make=False)
        self.assertEqual(self.guests()["hello"]["secrets"]["test-token"],
                         pk.fingerprint(key, "hello", "test-token", NEW), "the new value's")
        self.assertTrue(self.posts[-1][1].endswith("no downtime; secret test-token changed: applied"), self.posts[-1])
        self.assertNotIn("→", self.posts[-1][1], "secret drift only: no template drift text")
        with open(os.path.join(pk.LOGS, "metrics.jsonl"), encoding="utf-8") as f:
            refresh = [json.loads(x) for x in f if '"refresh"' in x][-1]
        self.assertEqual(refresh["secrets"], ["test-token"])
        self.assertIn("nothing to apply", self.forced("hello"), "applied: nothing left")
        self.assert_nothing_leaks(out)

    def test_same_identity_changed_swaps_and_removed_swaps_once(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        self.secret("hello-same", NEW)
        before = len(self.calls())
        out = self.forced("hello-same")
        self.assertIn("qemu/9003/status/shutdown", self.calls()[before:])
        self.assertIn("import-from=pvebakery:import/" + IMG1, self.calls()[before:], "the same image")
        self.assertIn("secret test-token changed: applied", self.posts[-1][1])
        self.assertEqual(self.vm(9003)["status"], "running")
        self.assertNotIn("swap", self.guests()["hello-same"])
        self.tree["launch-templates"]["hello-same"]["secrets"] = []
        before = len(self.calls())
        out += self.forced("hello-same")
        self.assertIn("qemu/9003/status/shutdown", self.calls()[before:], "a removed secret's file must go too")
        self.assertIn("secret test-token removed: applied", self.posts[-1][1])
        self.assertNotIn("secrets", self.guests()["hello-same"], "no secrets, no record")
        before = len(self.calls())
        self.assertIn("no template drift, nothing to apply", self.forced("hello-same"))
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assert_nothing_leaks(out)

    def test_no_record_swaps_once_on_a_refresh_by_name(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        self.edit_row("hello-same", lambda r: (r.pop("secrets"), r.pop("secrets_key")))   # a row from before
        before = len(self.calls())
        self.forced("hello-same")
        self.assertIn("qemu/9003/status/shutdown", self.calls()[before:])
        self.assertIn("secret test-token not recorded before: applied", self.posts[-1][1])
        self.assertIn("secrets", self.guests()["hello-same"], "recorded now")
        before = len(self.calls())
        self.forced("hello-same")
        self.assertNotIn("status/shutdown", self.calls()[before:], "once")

    def test_a_changed_key_id_swaps_once_and_records_with_the_new_key(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        old = self.guests()["hello"]["secrets_key"]
        with open(pk.FINGERPRINT_KEY, "wb") as f:   # replaced, or lost and made again
            f.write(os.urandom(32))
        self.forced("hello")
        self.assertIn("secret test-token recorded with another fingerprint key: applied", self.posts[-1][1])
        self.assertEqual(self.guests()["hello"]["active"], 9002)
        self.assertNotEqual(self.guests()["hello"]["secrets_key"], old)
        self.forced("hello")
        self.assertEqual(self.guests()["hello"]["active"], 9002, "once")

    def test_a_stopped_guest_isnt_swapped_for_secret_drift(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        st = self.node()
        st["vms"]["9003"]["status"] = "stopped"
        self.node(st)
        self.secret("hello-same", NEW)
        before = len(self.calls())
        self.forced("hello-same")
        self.assertNotIn("import-from", self.calls()[before:])

    def test_a_secret_that_cant_be_read_by_name_is_a_log_line_and_the_up_to_date_pass_runs(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        os.remove(os.path.join(self.sec, "test-token"))
        before, posts = len(self.calls()), len(self.posts)
        out = self.forced("hello-same")
        self.assertIn("hello-same: secrets not read (hello-same: secret test-token: ", out)
        self.assertIn("secret drift not checked", out)
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertEqual(self.posts[posts:], [])
        self.assertNotIn("hello-same", self.holds())

    def test_a_key_that_cant_be_read_never_swaps_for_secrets(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        with open(pk.FINGERPRINT_KEY, "wb") as f:
            f.write(b"short")   # not 32 bytes: unreadable as a key, and not made again
        before = len(self.calls())
        out = self.forced("hello-same")
        self.assertIn("hello-same: the secret fingerprint key can't be read or made: secret drift not checked", out)
        self.assertNotIn("status/shutdown", self.calls()[before:])

    def test_secret_drift_alone_swaps_even_when_the_config_cant_be_read_again(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        self.secret("hello-same", NEW)
        before = len(self.calls())
        with mock.patch.object(pk, "drift_config", side_effect=ValueError("bad")):   # only the swap's read
            out = self.forced("hello-same")
        self.assertIn("template drift not read before the swap (ValueError); its fields not applied", out)
        self.assertIn("qemu/9003/status/shutdown", self.calls()[before:], "the secret is still applied")
        self.assertIn("secret test-token changed: applied", self.posts[-1][1])

    # ---- pvebakery secrets status
    def status(self, recorded=False, name=None):
        out = []
        with mock.patch.object(pk.module("secretsrc").syslog, "syslog"):
            rc = pk.secrets_status(self.tree, name, recorded, out=out.append, err=out.append)
        return rc, "\n".join(out)

    def row(self, out, guest, secret):
        """The state column of <guest>'s <secret> line in secrets status's <out>."""
        for line in out.splitlines()[1:]:
            parts = line.split(None, 4)
            if parts[:2] == [guest, secret]:
                return parts[4]
        self.fail(f"no line for {guest} {secret}: {out}")

    def test_secrets_status_says_current_changed_removed_or_unknown_never_a_value(self):
        self.enable("hello", "hello-same")
        self.secret("hello")
        self.secret("hello-same", name="other")
        self.run_it()
        rc, out = self.status()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["guest", "secret", "source", "ref", "state"])
        self.assertEqual(self.row(out, "hello", "test-token"), "current")
        self.assertEqual(self.row(out, "hello-same", "other"), "current")
        self.assertEqual(self.row(out, "hello-ct", "hello-ct-test-secret"), "unknown (no guest)", "disabled: listed")
        self.secret("hello", NEW)
        lt = self.tree["launch-templates"]["hello-same"]
        lt["secrets"] = ["test-token"]   # other removed, test-token added
        rc, out = self.status()
        self.assertEqual(self.row(out, "hello", "test-token"), "changed")
        self.assertEqual(self.row(out, "hello-same", "test-token"), "unknown (not recorded)")
        self.assertEqual(self.row(out, "hello-same", "other"), "removed")
        rc, out = self.status(name="hello")
        self.assertEqual(len(out.splitlines()), 2, out)
        os.remove(os.path.join(self.sec, "test-token"))
        rc, out = self.status(name="hello")
        self.assertEqual(self.row(out, "hello", "test-token"), "unknown (not read)")
        rc, out = self.status(name="hello", recorded=True)
        self.assertEqual(self.row(out, "hello", "test-token"), "recorded")
        self.assertEqual(self.status(name="nope")[0], 2)
        os.remove(pk.FINGERPRINT_KEY)
        rc, out = self.status(name="hello")
        self.assertEqual(self.row(out, "hello", "test-token"), "unknown (no key)")
        self.assertFalse(os.path.exists(pk.FINGERPRINT_KEY), "never made by status")
        for x in (VALUE, NEW):
            self.assertNotIn(x, out)

    def test_secrets_status_reads_no_source_with_recorded_and_is_root_only(self):
        calls = os.path.join(self.d, "calls")
        cmd = os.path.join(self.d, "op.sh")
        with open(cmd, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$1" >> {calls}\nprintf "%s" "{VALUE}"\n')
        os.chmod(cmd, 0o755)
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [cmd, "{ref}"], "timeout": 2, "env": {}}})
        self.enable("hello")
        self.tree["launch-templates"]["hello"]["secrets"] = [{"source": "op", "ref": "op://v/i/f", "as": "pw"}]
        self.run_it()
        os.remove(calls)
        rc, out = self.status(recorded=True, name="hello")
        self.assertEqual(self.row(out, "hello", "pw"), "recorded")
        self.assertIn("op://v/i/f", out)
        self.assertFalse(os.path.exists(calls), "no source called")
        rc, out = self.status(name="hello")
        self.assertEqual(self.row(out, "hello", "pw"), "current")
        self.assertNotIn(VALUE, out)
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [cmd, "{ref}"], "timeout": 2, "env": {}}})
        with open(cmd, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 75\n")   # the source down: unknown, not a failure of the command
        rc, out = self.status(name="hello")
        self.assertEqual((rc, self.row(out, "hello", "pw")), (0, "unknown (not read)"))
        with open(pk.GUESTS, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(self.status(name="hello")[0], 1)
        err = io.StringIO()
        with mock.patch.object(pk, "secrets_root", return_value=False), contextlib.redirect_stderr(err):
            self.assertEqual(pk.main(["--root", bakery.TREE, "secrets", "status"]), 2)
        self.assertIn("secrets status: run it as root", err.getvalue())


if __name__ == "__main__":
    unittest.main()
