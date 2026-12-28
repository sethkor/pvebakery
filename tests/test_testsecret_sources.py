"""A pipeline's testSecrets from secret sources ({source, ref, as}): `check`'s rules (as a launch template's, without
{from, as}), the value reaching the test instance only, a source that fails (exit 1: recorded, its refs in the
sidecar, one ⚠️ a day per pipeline) or is down (exit 75, a hang: a setup back-off, one ⚠️ a day per source), neither
a ❌, nothing made before the read, and a leak grep over the build's files. Run: tests/run.sh
tests/test_testsecret_sources.py"""
import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest

import bakery
from _build import SECRET, SECRET_TEXT, SRCS, Helpers
from bakery import NOW, pk

VALUE = "t3st-s3cr3t-from-the-manager"   # the known value the leak grep looks for
ENTRY = {"source": "op", "ref": "op://ci/hello/token", "as": "api-token"}


class TestSecretsTree(bakery.TreeCase):
    """`check` on a pipeline's testSecrets: file names and {source, ref, as}, never {from, as}."""

    def setUp(self):
        super().setUp()
        bakery.patch(self, "SECRET_SOURCES", {
            "op": {"type": "command", "argv": ["/usr/local/sbin/op", "{ref}"], "timeout": 30, "env": {}},
            "test": {"type": "file", "path": "/etc/pve/priv/pvebakery/sources/t.yaml"}})

    def ts(self, *sec):
        self.edit("pipelines/hello.yml", lambda d: d.update(testSecrets=list(sec)))

    def test_file_names_and_source_entries_pass(self):
        self.ts("tok", dict(ENTRY))
        t = pk.check_all(self.root)
        self.assertEqual(pk.file_source_warnings(t), [])
        p = t["pipelines"]["hello"]
        self.assertEqual(pk.testsecret_files(p), ["tok"])
        self.assertEqual(pk.testsecret_refs(p), {"api-token": {"source": "op", "ref": "op://ci/hello/token"}})

    def test_bad_entries(self):
        for entry, msg in (({"source": "vault", "ref": "x", "as": "a"}, "testSecrets: source 'vault' isn't one of"),
                           ({"source": "op", "ref": "-x", "as": "a"}, "testSecrets: a's ref starts with -"),
                           ({"source": "op", "ref": "a\nb", "as": "a"}, "control character"),
                           ({"source": "op", "ref": "x", "as": "a/b"}, "testSecrets: names of files"),
                           ({"source": "op", "ref": "x"}, "missing as"),
                           ({"source": "op", "ref": "x", "as": "a", "from": "b"}, "unknown key from"),
                           ({"from": "deploy/key", "as": "k"}, "testSecrets: names of files"),   # decision 4
                           ("a b", "testSecrets: names of files")):
            with self.subTest(entry=entry):
                self.ts(entry)
                self.fails(msg)
        self.ts("a", {"source": "op", "ref": "x", "as": "a"})
        self.fails("testSecrets: each name once")
        self.assertIsNone(pk.testsecret_entry({"from": "d/k", "as": "k"}))

    def test_a_file_source_warns_naming_the_pipeline(self):
        self.ts({"source": "test", "ref": "a", "as": "a"})
        t = pk.check_all(self.root)
        self.assertEqual(pk.file_source_warnings(t),
                         ["secrets.sources.test: a file source, for testing only, used by pipeline hello"])


class TestSecretsBuild(Helpers, bakery.BuildBase):
    """A build whose testSecrets name a source, on the stub node."""

    def setUp(self):
        super().setUp()
        self.src = tempfile.mkdtemp()   # outside self.d: the leak grep walks all of that
        self.addCleanup(shutil.rmtree, self.src)

    def command(self, body, timeout=2):
        """Source op runs sh <body>; each run's arguments go to <src>/args (never the stub's own calls file)."""
        path = os.path.join(self.src, "op.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {self.src}/args\n{body}\n')
        os.chmod(path, 0o755)
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [path, "{ref}"],
                                             "timeout": timeout, "env": {}}})
        self.tree["pipelines"]["hello"]["testSecrets"] = [dict(ENTRY)]
        return path

    def args(self):
        try:
            with open(os.path.join(self.src, "args"), encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def daily(self):
        with open(pk.daily_path(), encoding="utf-8") as f:
            return json.load(f)

    def backoffs(self):
        with open(pk.backoff_path(pk.STATE), encoding="utf-8") as f:
            return json.load(f)

    def sidecar(self):
        with open(pk.refs_sidecar_path(pk.STATE), encoding="utf-8") as f:
            return json.load(f)

    def warnings(self, start):
        return [t for a, t in self.posts if a and t.startswith(start)]

    def assert_nothing_made(self):
        self.assertNotIn("qm create", self.calls(), "no instance before the read")
        self.assertEqual(self.node().get("vms", {}), {})
        self.assertFalse([t for _, t in self.posts if t.startswith(":x:")], "never a ❌ on its own")

    def assert_no_leak(self, out):
        """The known value in none of: the journal (<out>), the notifications, the stub's command lines, and every
        file under the stub's directory (metrics.jsonl, the run directory's logs, state.json, backoff.json, the
        sidecar, daily.json) but the stub node's own state, which plays the test instance's disk."""
        self.assertNotIn(VALUE, out)
        self.assertNotIn(VALUE, "".join(t for _, t in self.posts))
        self.assertNotIn(VALUE, self.calls(), "never on a command line")
        for root, _, files in os.walk(self.d):
            for f in files:
                path = os.path.join(root, f)
                if path == self.stub.state_file:
                    continue
                with open(path, "rb") as fh:
                    self.assertNotIn(VALUE.encode(), fh.read(), path)

    def test_a_sourced_test_secret_reaches_the_test_instance_only(self):
        path = self.command(f'printf "%s" "{VALUE}"')
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [path, "--tag", "{guest}", "{ref}"],
                                             "timeout": 2, "env": {}}})
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.node()["files"], {"/run/pvebakery/secrets/api-token": VALUE})
        self.assertEqual(self.args(), ["--tag bake-hello-1-test op://ci/hello/token"], "{guest}: the test instance")
        c = self.calls()
        test_vm = re.search(r"qm create (\d+) --name bake-hello-1-test", c).group(1)
        self.assertEqual(re.findall(r"qm guest exec (\d+) --pass-stdin 1", c), [test_vm],
                         "on stdin, the test instance only: never the build instance")
        self.assertIn("pipeline hello: secret api-token resolved (op)", out)
        self.assertIn("secret source op: 1 refs, 0 failed", out)
        with open(os.path.join(pk.LOGS, "metrics.jsonl"), encoding="utf-8") as f:
            m = [json.loads(x) for x in f if '"secret-source"' in x]
        self.assertEqual([(x["source"], x["refs"], x["failed"], x["temporary"]) for x in m], [("op", 1, 0, 0)])
        self.assertFalse(os.path.exists(pk.refs_sidecar_path(pk.STATE)), "no failure: no sidecar")
        self.assert_no_leak(out)

    def test_a_sources_stderr_is_in_the_journal_and_in_no_file(self):
        """Whether its read fails or works: more users can read a build's run.log than the journal."""
        for body, code in ((f'echo "{VALUE}" >&2; exit 1', 1), (f'echo "{VALUE}" >&2; printf x', 0)):
            with self.subTest(code=code):
                self.command(body)
                rc, out = self.run_it()
                self.assertEqual(rc, code, out)
                self.assertIn(f"secret source op: {VALUE}\n", out)
                logs = [os.path.join(d, "run.log") for d, _, fs in os.walk(pk.LOGS) if "run.log" in fs]
                self.assertTrue(logs, "the build has a run.log, which the leak grep reads")
                self.assert_no_leak("")   # not <out>: the journal has it on purpose

    def test_file_and_source_entries_together(self):
        self.secret_setup()
        self.command(f'printf "%s" "{VALUE}"')
        self.tree["pipelines"]["hello"]["testSecrets"] = [SECRET, dict(ENTRY)]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.node()["files"], {f"/run/pvebakery/secrets/{SECRET}": SECRET_TEXT,
                                                "/run/pvebakery/secrets/api-token": VALUE})
        self.assertEqual(pk.secrets_present(self.tree["pipelines"]["hello"]), {SECRET: True}, "files only")

    def test_a_permanent_failure_is_recorded_with_its_refs_and_warns_once_a_day(self):
        self.command('echo "no such item" >&2; exit 1')
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assert_nothing_made()
        self.assertEqual(self.warnings(":warning: image pipeline hello"), [
            ":warning: image pipeline hello not built: secret api-token: source op, ref "
            "op://ci/hello/token: exit 1; the journal has its stderr; nothing made. A changed testSecrets entry "
            "retries; a fix in the manager alone needs `pvebakery run hello`"])
        state = self.state()
        self.assertEqual(state["hello"]["failed"]["stage"], "setup test secrets source")
        self.assertEqual(state["hello"]["failed"]["testSecrets"], {}, "no file entries: an empty presence map, "
                         "so a file entry added later retries")
        pk.check_state(state, "state")   # no new key in state.json: an older pvebakery still reads it
        self.assertEqual(self.sidecar(), {"hello": {"api-token": {"source": "op", "ref": "op://ci/hello/token"}}})
        self.assertNotIn("hello", self.backoffs(), "recorded, not backed off")
        loaded = pk.load_state(pk.STATE)
        self.assertEqual(pk.plan(self.tree, loaded, SRCS, NOW)[0][1], "failed", "the same refs: not again")
        rc, out2 = self.run_it()   # by hand, the same day: fails again, no second ⚠️
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.warnings(":warning: image pipeline hello")), 1, "once a day per pipeline")
        self.assertFalse(self.warnings(":warning: secret source op"), "permanent: the pipeline's, not the source's")
        self.tree["pipelines"]["hello"]["testSecrets"] = [dict(ENTRY, ref="op://ci/hello/token2")]
        self.assertEqual(pk.plan(self.tree, pk.load_state(pk.STATE), SRCS, NOW)[0][1], "build", "a new ref: a retry")
        self.assert_no_leak(out + out2)

    def test_a_good_build_clears_the_record_and_the_sidecar_entry(self):
        self.command("exit 1")
        self.assertEqual(self.run_it()[0], 1)
        self.command(f'printf "%s" "{VALUE}"')
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("failed", self.state()["hello"])
        self.assertEqual(self.sidecar(), {}, "emptied")
        self.assertNotIn("test-secrets:hello", self.daily().get("alerted", {}), "read again: a later ⚠️ may post")

    def test_a_source_thats_down_backs_off_and_warns_once_a_day_per_source(self):
        self.command("exit 75")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assert_nothing_made()
        self.assertEqual(self.warnings(":warning: secret source op"), [
            ":warning: secret source op unavailable: pipeline hello not built, retried after 6 h"])
        self.assertNotIn("failed", self.state().get("hello", {}), "not recorded: it may come back")
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup test secrets source")
        self.assertEqual(pk.plan(self.tree, pk.load_state(pk.STATE), SRCS, NOW)[0][1], "backing off")
        self.assertIn("pipeline hello: secret api-token: source op, ref op://ci/hello/token: exit 75 (try again)",
                      out)
        self.run_it()
        self.assertEqual(len(self.warnings(":warning: secret source op")), 1, "once a day")
        self.assertFalse(self.warnings(":warning: image pipeline hello"), "one per source, not per pipeline")
        self.assert_no_leak(out)

    def test_a_source_thats_down_beside_a_bad_daily_json_still_warns_once_a_day(self):
        self.command("exit 75")
        os.makedirs(pk.CLUSTER_LIB, exist_ok=True)
        with open(pk.daily_path(), "w", encoding="utf-8") as f:
            f.write("{trunc")
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assertIn("daily.json unreadable (JSONDecodeError); a warning may post again", out)
        self.assertIn("secret-source:op", self.daily()["alerted"], "written afresh")
        self.run_it()
        self.assertEqual(len(self.warnings(":warning: secret source op")), 1)

    def test_a_hang_is_temporary_and_takes_one_timeout(self):
        self.command("exec sleep 30", timeout=1)
        rc, out = self.run_it()
        self.assertEqual(rc, 1)
        self.assert_nothing_made()
        self.assertIn("no answer in 1 s", out)
        self.assertEqual(self.backoffs()["hello"]["stage"], "setup test secrets source")
        self.assertEqual(len(self.warnings(":warning: secret source op")), 1)

    def test_a_file_source_says_testing_only_on_the_check_mark(self):
        path = os.path.join(self.src, "t.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"r: {VALUE}\n")
        os.chmod(path, 0o600)
        self.patch("SECRET_SOURCES", {"test": {"type": "file", "path": path}})
        self.tree["pipelines"]["hello"]["testSecrets"] = [{"source": "test", "ref": "r", "as": "pw"}]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        ok = [t for a, t in self.posts if not a and t.startswith(":white_check_mark: image ")]
        self.assertEqual(len(ok), 1, self.posts)
        self.assertTrue(ok[0].endswith("; test secrets from file source test: testing only"), ok[0])
        self.assertEqual(self.node()["files"], {"/run/pvebakery/secrets/pw": VALUE})
        self.assert_no_leak(out)

    def test_a_bad_sidecar_is_ignored_and_counts_the_refs_unchanged(self):
        self.command("exit 1")
        self.assertEqual(self.run_it()[0], 1)
        with open(pk.refs_sidecar_path(pk.STATE), "w", encoding="utf-8") as f:
            f.write('{"hello": {"api-token": "op"}}')
        self.tree["pipelines"]["hello"]["testSecrets"] = [dict(ENTRY, ref="op://other")]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            state = pk.load_state(pk.STATE)
        self.assertIn("testsecret-refs.json ignored", err.getvalue())
        self.assertEqual(pk.plan(self.tree, state, SRCS, NOW)[0][1], "failed", "can't tell: unchanged")


if __name__ == "__main__":
    unittest.main()
