"""Secret fingerprints and rotation (secretprints): the keyed record in guests.json and its key file, secret_drift
(changed, added, removed, no record, another key), a refresh by name that swaps for secret drift alone (two-slots and
same-identity VMs; a container's is in test_refresh_lxc), its summary text and metrics, the baseline rule,
`pvebakery secrets status`, and the scheduled run's rotation check (secretRotation auto, notify and manual, once a day,
the baseline on an upgrade, a failed rotation not tried again with the same values, never in a build's refreshes). A
fingerprint and the key never reach the journal, a notification or metrics.
Run: tests/run.sh tests/test_secret_rotation.py"""
import contextlib
import datetime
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

VALUE, NEW, THIRD = "s3cr3t-one", "s3cr3t-two", "s3cr3t-three"
IMG1 = "img-hello-1.0.0-1.qcow2"


class Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)

    journal_line = line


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
        self.assertIsNone(pk.fingerprint_key(), "a fresh short file may be another run's, still being written")

    def test_a_short_key_file_left_by_a_killed_run_is_made_again_and_a_long_one_is_said(self):
        os.makedirs(os.path.dirname(pk.FINGERPRINT_KEY))
        with open(pk.FINGERPRINT_KEY, "wb"):
            pass   # empty: killed between _make_key's O_EXCL create and its write
        old = os.stat(pk.FINGERPRINT_KEY).st_mtime - 3600
        os.utime(pk.FINGERPRINT_KEY, (old, old))
        self.assertIsNone(pk.fingerprint_key(make=False), "only made again when asked to make one")
        key = pk.fingerprint_key()
        self.assertEqual(len(key), 32)
        self.assertEqual(pk.fingerprint_key(make=False), key, "written whole")
        self.assertIsNone(pk.fingerprint_key_problem())
        with open(pk.FINGERPRINT_KEY, "wb") as f:
            f.write(os.urandom(40))   # too long: not a half-written key, so never replaced by itself
        os.utime(pk.FINGERPRINT_KEY, (old, old))
        self.assertIsNone(pk.fingerprint_key())
        self.assertEqual(os.stat(pk.FINGERPRINT_KEY).st_size, 40)
        why = pk.fingerprint_key_problem()
        self.assertTrue(why.startswith(f"unreadable key (too long: delete {pk.FINGERPRINT_KEY} and the next "
                                       "refresh makes a new one"), why)
        log = Log()
        self.assertEqual(pk.secret_record(self.lt, {"a": VALUE}, log), {})
        self.assertEqual(log.lines, [f"app: secret fingerprints not recorded: {why}"])
        os.remove(pk.FINGERPRINT_KEY)
        self.assertEqual(pk.fingerprint_key_problem(), "no key")

    def test_rotation_mode_defaults_and_digest(self):
        self.assertEqual(pk.rotation_mode({"refresh": "two-slots"}), "auto")
        self.assertEqual(pk.rotation_mode({"refresh": "same-identity"}), "notify")
        self.assertEqual(pk.rotation_mode({"refresh": "two-slots", "secretRotation": "manual"}), "manual")
        self.assertEqual(pk.rotation_digest({"a": "1", "b": "2"}), pk.rotation_digest({"b": "2", "a": "1"}))
        self.assertNotEqual(pk.rotation_digest({"a": "1"}), pk.rotation_digest({"a": "2"}))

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
        with mock.patch.object(pk.module("secretprints"), "fingerprint", side_effect=RuntimeError(VALUE)):
            self.assertEqual(pk.secret_record(self.lt, {"a": VALUE}, log), {})
        self.assertEqual(log.lines, ["app: secret fingerprints not recorded (RuntimeError); the next refresh records "
                                     "them"])

    def test_a_name_two_modules_define_is_patched_on_one(self):
        """pgpkey and secretprints each define fingerprint: setting pk.fingerprint refuses rather than give one the
        other's (patched, then restored to the merged namespace's), and patching one module leaves the other's."""
        pgp, sp = pk.module("pgpkey"), pk.module("secretprints")
        before = (pgp.fingerprint, sp.fingerprint)
        self.assertIsNot(*before)
        with self.assertRaisesRegex(AttributeError, "pvebakery.pgpkey, pvebakery.secretprints each have their own "
                                                    "fingerprint"):
            pk.fingerprint = sp.fingerprint
        with mock.patch.object(sp, "fingerprint", side_effect=RuntimeError(VALUE)):
            self.assertIs(pgp.fingerprint, before[0])
        self.assertEqual((pgp.fingerprint, sp.fingerprint), before)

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


class SecretsBase(bakery.RefreshBase):
    """RefreshBase with SECRETS_DIR in the test directory and helpers for secrets."""

    def setUp(self):
        super().setUp()
        self.sec = os.path.join(self.d, "secrets")
        os.makedirs(self.sec)
        self.patch("SECRETS_DIR", self.sec)

    def secret(self, lt, value=VALUE, name="test-token"):
        with open(os.path.join(self.sec, name), "w", encoding="utf-8") as f:
            f.write(value)
        self.tree["launch-templates"][lt]["secrets"] = [name]

    def scheduled(self, now=NOW, rc=0, clock=None):
        """The scheduled run (`pvebakery refresh` with no names): every enabled guest, its secrets checked."""
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(pk.module("secretsrc").syslog, "syslog"):
            self.assertEqual(pk.refresh_all(self.tree, now, clock=clock, rotate=True), rc, out.getvalue())
        return out.getvalue()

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
        for x in [VALUE, NEW, THIRD, key.hex(), *prints]:
            self.assertNotIn(x, said)
        for path in (pk.GUESTS, pk.holds_path(), pk.daily_path()):   # the state files: never a value
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except FileNotFoundError:
                continue
            for x in (VALUE, NEW, THIRD):
                self.assertNotIn(x, text, path)


class RotationByName(SecretsBase):
    """A refresh by name of a guest on its target image swaps for secret drift alone."""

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
        self.assertIn("; template drift not checked nor applied (the config couldn't be read again before the swap)",
                      self.posts[-1][1], "the ✅ says what wasn't applied")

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
        with open(pk.FINGERPRINT_KEY, "wb") as f:
            f.write(b"short")
        rc, out = self.status(name="hello")
        self.assertEqual(self.row(out, "hello", "test-token"), "unknown (unreadable key)")
        os.remove(pk.FINGERPRINT_KEY)
        rc, out = self.status(name="hello")
        self.assertEqual(self.row(out, "hello", "test-token"), "unknown (no key)")
        self.assertFalse(os.path.exists(pk.FINGERPRINT_KEY), "never made by status")
        for x in (VALUE, NEW):
            self.assertNotIn(x, out)

    def test_secrets_status_reads_no_source_with_recorded_and_is_root_only(self):
        calls = os.path.join(self.d, "op-calls")   # not the stub node's own `calls` log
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


class ScheduledRotation(SecretsBase):
    """The scheduled run's check of an up-to-date guest's secrets (secretRotation)."""

    def day(self, n):
        return NOW + datetime.timedelta(hours=21 * n)

    def test_an_upgrade_baselines_with_one_notice_and_no_swap(self):
        self.enable("hello", "hello-same")
        self.secret("hello")
        self.secret("hello-same")
        self.run_it()
        for n in ("hello", "hello-same"):   # rows from before A4
            self.edit_row(n, lambda r: (r.pop("secrets"), r.pop("secrets_key")))
        before, posts = len(self.calls()), len(self.posts)
        out = self.scheduled()
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertIsNone(self.vm(9002), "no new slot")
        self.assertEqual(self.posts[posts:], [(False, ":information_source: fingerprints recorded for hello, "
                                                      "hello-same: refresh them by name to be sure they match")])
        for n in ("hello", "hello-same"):
            self.assertIn("secrets", self.guests()[n])
            self.assertEqual(self.guests()[n]["secrets_checked"], pk.stamp(NOW))
        posts = len(self.posts)
        self.scheduled(self.day(1))
        self.assertEqual(self.posts[posts:], [], "baselined: nothing changed since")
        self.assert_nothing_leaks(out)

    def test_auto_swaps_inside_the_window_once_a_day_and_not_outside_it(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        self.tree["launch-templates"]["hello"]["refreshWindow"] = "03:00-04:00"
        self.secret("hello", NEW)
        out = self.scheduled(clock=lambda: datetime.datetime(2026, 10, 17, 2, 50))
        self.assertIn("refresh hello: outside its window 03:00-04:00; at the next one", out)
        self.assertIsNone(self.vm(9002))
        self.assertNotIn("secrets_checked", self.guests()["hello"], "not checked outside its window")
        out += self.scheduled(clock=lambda: datetime.datetime(2026, 10, 17, 3, 30))
        self.assertIn("hello: up to date, but secret test-token changed: swapping onto the same image to apply them "
                      "(secretRotation auto)", out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG1))
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], NEW)
        row = self.guests()["hello"]
        self.assertEqual((row["active"], row["image"], row["secrets_checked"]), (9002, IMG1, pk.stamp(NOW)))
        self.assertTrue(self.posts[-1][1].startswith(":white_check_mark: hello refreshed: VM 9002 runs " + IMG1))
        self.assertTrue(self.posts[-1][1].endswith("; secret test-token changed: rotated (secretRotation auto)"),
                        self.posts[-1])
        self.assertFalse(self.posts[-1][0])
        with open(os.path.join(pk.LOGS, "metrics.jsonl"), encoding="utf-8") as f:
            self.assertEqual([json.loads(x) for x in f if '"refresh"' in x][-1]["secrets"], ["test-token"])
        self.secret("hello", THIRD)
        out += self.scheduled(NOW + datetime.timedelta(hours=19), clock=lambda: datetime.datetime(2026, 10, 18, 3, 30))
        self.assertEqual(self.guests()["hello"]["active"], 9002, "checked under 20 hours ago: not again")
        out += self.scheduled(self.day(1), clock=lambda: datetime.datetime(2026, 10, 18, 3, 30))
        self.assertEqual(self.guests()["hello"]["active"], 9001, "a day on: rotated again")
        self.assert_nothing_leaks(out)

    def test_a_busy_guest_waits_for_its_rotation_counted_as_a_rotation(self):
        probe = "/usr/local/bin/idle-probe"
        self.enable("hello")
        self.secret("hello")
        self.tree["launch-templates"]["hello"]["idleCheck"] = {"command": probe}
        self.run_it()
        self.secret("hello", NEW)
        self.node(fail=[probe])
        out = self.scheduled()
        self.assertIn("hello: up to date, but secret test-token changed: swapping onto the same image to apply them "
                      "(secretRotation auto)", out)
        self.assertIn("hello: not refreshed now: VM 9001 isn't idle (exit 1: boom); window 1 of 7", out)
        self.assertIsNone(self.vm(9002), "no new slot while the active one is busy")
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], VALUE, "not applied")
        row = pk.load_json(pk.idle_path())["hello"]
        self.assertEqual((row["skips"], row.get("rotation")), (1, True), "kept while the rotation is pending")
        self.node(fail=[])
        out += self.scheduled(self.day(1))
        self.assertIn("hello: idleCheck passed in VM 9001", out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG1), out)
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], NEW)
        self.assertNotIn("hello", pk.load_json(pk.idle_path()), "rotated: its count ends")
        self.assert_nothing_leaks(out)

    def test_a_failed_auto_rotation_isnt_retried_with_the_same_values_but_is_with_new_ones(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        self.secret("hello", NEW)
        self.node(fail=["9002|systemctl is-active -q hello.service"])   # the new value fails the health check
        out = self.scheduled(rc=1)
        self.assertEqual(self.vm(9001)["status"], "running", "the old slot never stopped")
        self.assertIsNone(self.vm(9002))
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn("guest hello not refreshed (health check)", text)
        self.assertIn("(a secret rotation)", text)
        self.assertIn("Not tried again with these values: changed values, a new image or `", text)
        self.assertNotIn("Held", text, "not an image's hold")
        hold = self.holds()["hello"]
        self.assertEqual((hold["image"], hold["step"]), (IMG1, "health check"))
        self.assertNotIn("template", hold, "held() never takes it for an image's hold")
        self.assertEqual(hold["rotation"], pk.rotation_digest(
            {"test-token": pk.fingerprint(pk.fingerprint_key(make=False), "hello", "test-token", NEW)}))
        posts = len(self.posts)
        out += self.scheduled(self.day(1))
        self.assertIsNone(self.vm(9002), "the same values: not tried again")
        self.assertIn("hello: up to date, but secret test-token changed: a rotation to these values failed at health "
                      "check", out)
        warned = [t for a, t in self.posts[posts:]]
        self.assertEqual(len(warned), 1, warned)
        self.assertIn(":warning: guest hello: secret test-token changed in secrets.dir, but its rotation failed at "
                      "health check", warned[0])
        out += self.scheduled(self.day(1) + datetime.timedelta(hours=1))
        self.assertEqual(len(self.posts), posts + 1, "under a day: not checked again")
        self.secret("hello", THIRD)
        self.node(fail=[])
        out += self.scheduled(self.day(2))
        self.assertEqual(self.guests()["hello"]["active"], 9002, "new values: tried again")
        self.assertNotIn("hello", self.holds(), "a rotation that worked ends it")
        self.assert_nothing_leaks(out)

    # ---- a runner whose manifests are behind: the guest's own image is its target meanwhile

    def recorded_build(self, n):
        """state.json's last good build of hello: above this node's newest manifest, another runner built it since."""
        st = self.state()
        st["hello"]["build"] = n
        pk.write_json(pk.STATE, st)

    def without_manifest(self):
        """hello's guest on build 1, whose manifest this node lacks; returns a function that puts it back."""
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        path = os.path.join(pk.LIB, "images", "hello", "1.0.0-1.json")
        away = os.path.join(self.d, "1.0.0-1.json.away")   # not beside it: any file there is read as a manifest
        os.rename(path, away)
        self.secret("hello", NEW)
        return lambda: os.rename(away, path)

    def test_a_rotation_goes_ahead_while_a_newer_builds_manifest_is_missing(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        self.recorded_build(2)
        self.secret("hello", NEW)
        out = self.scheduled()
        self.assertEqual(self.guests()["hello"]["active"], 9002, out)
        self.assertEqual((self.vm(9002)["status"], self.vm(9002)["image"]), ("running", IMG1), "its own image")
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/test-token"], NEW)
        self.assert_nothing_leaks(out)

    def test_a_rotation_waits_for_the_manifest_of_the_image_its_guest_runs(self):
        """No manifest, no sha512 to check the image against: the swap waits, said once, not recorded as failed."""
        put_back = self.without_manifest()
        posts = len(self.posts)
        out = self.scheduled()
        self.assertIsNone(self.vm(9002), "no new slot")
        self.assertEqual(self.vm(9001)["status"], "running")
        said = [t for _, t in self.posts[posts:] if "guest hello: secret test-token changed" in t]
        self.assertEqual(len(said), 1, self.posts[posts:])
        self.assertIn(f"{IMG1}, the image it runs, has no manifest on {bakery.LOCAL}", said[0])
        self.assertFalse([t for _, t in self.posts[posts:] if t.startswith(":x:")])
        self.assertNotIn("hello", self.holds(), "not a failed rotation")
        put_back()
        out += self.scheduled(self.day(1))
        self.assertEqual(self.guests()["hello"]["active"], 9002, "the next day's check, with the manifest here")
        self.assertEqual(self.vm(9002)["image"], IMG1)
        self.assert_nothing_leaks(out)

    def test_a_refresh_by_name_that_needs_the_missing_manifest_fails_with_nothing_changed(self):
        self.without_manifest()
        out = self.forced("hello", rc=1)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertIn(f"guest hello not refreshed (image): {IMG1}, the image it runs, has no manifest on "
                      f"{bakery.LOCAL}", text)
        self.assertTrue(text.endswith("The guest that ran before still runs."), text)
        self.assertIsNone(self.vm(9002))
        self.assertEqual(self.vm(9001)["status"], "running")
        self.assertNotIn("hello", self.holds())
        self.assert_nothing_leaks(out)

    def test_a_rotation_that_fails_while_the_manifests_are_behind_isnt_tried_again(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        self.recorded_build(2)
        self.secret("hello", NEW)
        self.node(fail=["9002|systemctl is-active -q hello.service"])
        out = self.scheduled(rc=1)
        self.assertEqual(self.holds()["hello"]["image"], IMG1, "recorded for the image it was tried on")
        made = self.calls().count("/qemu --vmid 9002 ")
        out += self.scheduled(self.day(1))
        self.assertEqual(self.calls().count("/qemu --vmid 9002 "), made, "the same values on the same image")
        self.assert_nothing_leaks(out)

    def test_notify_warns_once_a_day_and_never_swaps(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        self.secret("hello-same", NEW)
        before, posts = len(self.calls()), len(self.posts)
        out = self.scheduled()
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertIn("hello-same: up to date, but secret test-token changed: not applied (secretRotation notify)",
                      out)
        self.assertEqual(len(self.posts), posts + 1)
        alert, text = self.posts[-1]
        self.assertTrue(alert)
        self.assertTrue(text.startswith(":warning: guest hello-same: secret test-token changed in secrets.dir, not "
                                        "applied: `"), text)
        out += self.scheduled(NOW + datetime.timedelta(hours=1))
        self.assertEqual(len(self.posts), posts + 1, "checked under 20 hours ago: not again")
        self.edit_row("hello-same", lambda r: r.pop("secrets_checked"))   # checked again the same day
        again = self.scheduled(NOW + datetime.timedelta(hours=2))
        out += again
        self.assertIn("not applied (secretRotation notify)", again, "checked")
        self.assertEqual(len(self.posts), posts + 1, "one ⚠️ a day")
        out += self.scheduled(NOW + datetime.timedelta(hours=23))   # 21 hours after the last check, the next day
        self.assertEqual(len(self.posts), posts + 2, "and again the next day")
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assert_nothing_leaks(out)

    def source(self):
        """hello's one secret from a command source that records each call; returns the calls file (not the stub
        node's own `calls` log, beside it)."""
        calls = os.path.join(self.d, "op-calls")
        cmd = os.path.join(self.d, "op.sh")
        with open(cmd, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$1" >> {calls}\nprintf "%s" "{VALUE}"\n')
        os.chmod(cmd, 0o755)
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [cmd, "{ref}"], "timeout": 2, "env": {}}})
        self.tree["launch-templates"]["hello"]["secrets"] = [{"source": "op", "ref": "op://v/i/f", "as": "pw"}]
        return calls

    def test_manual_never_calls_a_source(self):
        self.enable("hello")
        calls = self.source()
        self.run_it()
        self.assertTrue(os.path.exists(calls), "the launch read it")
        os.remove(calls)
        self.tree["launch-templates"]["hello"]["secretRotation"] = "manual"
        out = self.scheduled()
        self.assertFalse(os.path.exists(calls), f"manual: no source called\n{out}")
        self.assertNotIn("secrets_checked", self.guests()["hello"])
        self.tree["launch-templates"]["hello"]["secretRotation"] = "auto"
        out = self.scheduled()
        self.assertTrue(os.path.exists(calls), "auto: read")
        self.assertIn("hello: up to date; secrets checked, none changed", out)
        self.assertIsNone(self.vm(9002))

    def test_a_build_run_never_checks(self):
        self.enable("hello")
        self.secret("hello")
        self.run_it()
        self.secret("hello", NEW)
        real, seen = pk.refresh_all, []
        with mock.patch.object(pk, "rotation_check", return_value=None) as check, \
                mock.patch.object(pk, "refresh_all", lambda *a, **kw: seen.append(kw) or real(*a, **kw)):
            self.run_it()
        self.assertTrue(seen, "the build refreshed its guests")
        self.assertFalse(any(kw.get("rotate") for kw in seen), seen)
        self.assertEqual(check.call_count, 0)
        self.assertNotIn("secrets_checked", self.guests()["hello"])

    def test_a_failure_acting_on_drift_warns_and_never_swaps(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        self.secret("hello-same", NEW)
        before, posts = len(self.calls()), len(self.posts)
        with mock.patch.object(pk, "rotation_held", side_effect=RuntimeError("boom")):
            out = self.scheduled()
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertIn("hello-same: up to date; secrets changed, but acting on it failed (RuntimeError); the next "
                      "check (within a day) tries", out)
        self.assertEqual(len(self.posts), posts + 1)
        self.assertIn("the rotation check failed acting on it (RuntimeError)", self.posts[-1][1])

    def test_a_secret_that_cant_be_read_in_the_check_never_skips_the_up_to_date_work(self):
        self.enable("hello-same")
        self.secret("hello-same")
        self.run_it()
        os.remove(os.path.join(self.sec, "test-token"))
        # Straight into the checked tree, past check_all: only the up-to-date pass's call order matters here.
        self.tree["launch-templates"]["hello-same"]["githubRunner"] = {"app": "github-app", "register": ["/r.sh"]}
        order, real = [], pk.rotation_check

        def check(*a, **kw):
            order.append("check")
            return real(*a, **kw)
        before, posts = len(self.calls()), len(self.posts)
        with mock.patch.object(pk.Guest, "sync_files", lambda g: order.append("files")), \
                mock.patch.object(pk.Guest, "activate", lambda g: order.append("ha")), \
                mock.patch.object(pk, "reregister", lambda g, log: order.append("runner")), \
                mock.patch.object(pk, "rotation_check", check):
            out = self.scheduled()
        self.assertEqual(order, ["ha", "files", "runner", "check"], "HA, files and the runner first, then the check")
        self.assertIn("hello-same: up to date; secrets not read (hello-same: secret test-token: ", out)
        self.assertIn("rotation not checked, the next run tries", out)
        self.assertNotIn("status/shutdown", self.calls()[before:])
        self.assertNotIn("secrets_checked", self.guests()["hello-same"], "the next run tries again")
        warned = [t for a, t in self.posts[posts:]]
        self.assertEqual(len(warned), 1, warned)
        self.assertIn(":warning: guest hello-same: its secrets weren't read for the rotation check", warned[0])

    def test_secret_rotation_is_checked(self):
        tc = bakery.TreeCase()
        tc.setUp()
        self.addCleanup(tc.doCleanups)
        tc.edit(os.path.join("launch-templates", "hello.yml"), lambda doc: doc.update(secretRotation="sometimes"))
        with self.assertRaises(pk.Invalid) as cm:
            pk.check_all(tc.root)
        self.assertIn("secretRotation: auto, notify or manual", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
