"""Secret sources (pvebakery.yaml's secrets.sources, a launch template's {source, ref, as} secrets, secretsrc): the
config's checks, the tree's, the command runner's contract (a new session whose whole group dies, the fixed
environment, strict UTF-8, the cap, exit 75), the file source, the run's memo and a source that's down, the
sanitised errors, the once-a-day warnings, the metrics line, and a leak grep: a known value appears nowhere it
mustn't. Run: tests/run.sh tests/test_secret_sources.py"""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import bakery
from bakery import pk
from test_config import ConfigBase

VALUE = "s3cr3t-from-the-manager"   # the known value the leak grep looks for


class Log:
    """A log object as a run's: lines collected."""

    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)

    journal_line = line


class SourcesConfig(ConfigBase):
    """secrets.sources: none by default; each checked by its type, its argv, env and paths."""
    CMD = "secrets:\n  sources:\n    op:\n      type: command\n      argv: [/usr/local/sbin/pvebakery-op, \"{ref}\"]\n"

    def test_none_by_default_and_each_type(self):
        self.assertEqual({}, pk.load_config(None)["secrets.sources"])
        self.assertEqual({}, pk.load_config(self.write("secrets:\n  sources:\n"))["secrets.sources"])
        cfg = pk.load_config(self.write(
            self.CMD + "    aws:\n      type: command\n      argv: [/usr/local/sbin/aws-sm, --tag, \"{guest}\", "
            "\"{ref}\"]\n      timeout: 5\n      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config, "
            "SOPS_AGE_KEY_FILE: /etc/pve/priv/pvebakery/sources/age.key, HTTPS_PROXY: \"http://proxy:3128\"}\n"
            "    test:\n      type: file\n      path: /etc/pve/priv/pvebakery/sources/test-secrets.yaml\n"))
        self.assertEqual(cfg["secrets.sources"], {
            "op": {"type": "command", "argv": ["/usr/local/sbin/pvebakery-op", "{ref}"], "timeout": 30, "env": {}},
            "aws": {"type": "command", "argv": ["/usr/local/sbin/aws-sm", "--tag", "{guest}", "{ref}"], "timeout": 5,
                    "env": {"AWS_CONFIG_FILE": "/etc/pve/priv/pvebakery/sources/aws/config",
                            "SOPS_AGE_KEY_FILE": "/etc/pve/priv/pvebakery/sources/age.key",
                            "HTTPS_PROXY": "http://proxy:3128"}},
            "test": {"type": "file", "path": "/etc/pve/priv/pvebakery/sources/test-secrets.yaml"}})
        self.assertEqual(self.fresh(self.CMD).SECRET_SOURCES["op"]["timeout"], 30)

    def test_bad_sources_fail_naming_the_line(self):
        c = self.CMD
        for text, msg, line in (
                ("secrets:\n  sources: [a]\n", "secrets.sources: expected a mapping", 2),
                (c.replace("op:", "Op:"), "secrets.sources.Op: a secret source's name", 3),
                (c.replace("type: command", "type: vault"), "secrets.sources.op.type: one of command, file", 4),
                ("secrets:\n  sources:\n    op:\n      type: command\n", "secrets.sources.op: missing argv", 4),
                (c.replace('"{ref}"', "--ref"), "{ref} as a whole argument at least once", 5),
                (c.replace('"{ref}"', '"op://{ref}"'), "never inside another word", 5),
                (c.replace('pvebakery-op, "{ref}"', 'pvebakery-op, "{ref}", "x{ref}"'), "never inside another", 5),
                (c.replace("/usr/local/sbin/pvebakery-op", '"/usr/{guest}/op"'), "no field in the command's first", 5),
                (c.replace('"{ref}"', '"{ref}", "{vault}"'), "unknown field(s) vault", 5),
                (c.replace("/usr/local/sbin/", ""), "the command's first word must be an absolute path", 5),
                (c + "      timeout: 0\n", "secrets.sources.op.timeout: a whole number of seconds (1-120)", 6),
                (c + "      timeout: 121\n", "(1-120)", 6),
                (c + "      timeout: \"30\"\n", "(1-120)", 6),
                (c + "      path: /x\n", "unknown key secrets.sources.op.path", 6),
                (c + "      env: [A]\n", "secrets.sources.op.env: a mapping", 6),
                (c + "      env: {PATH: /bin}\n", "env.PATH: PATH is part of the fixed environment", 6),
                (c + "      env: {LANG: C}\n", "env.LANG: LANG is part of the fixed", 6),
                (c + "      env: {LD_PRELOAD: /x.so}\n", "env.LD_PRELOAD: LD_PRELOAD is part of", 6),
                (c + "      env: {OP_SERVICE_ACCOUNT_TOKEN: ops_abc}\n", "looks like a credential", 6),
                (c + "      env: {VAULT_SECRET_ID: abc}\n", "looks like a credential", 6),
                (c + "      env: {HTTPS_PROXY: \"http://u:p@proxy:3128\"}\n", "a URL with a user or password", 6),
                (c + "      env: {HTTPS_PROXY: \"http://token@proxy\"}\n", "a URL with a user or password", 6),
                (c + "      env: {\"A B\": x}\n", "a variable's name is letters", 6),
                (c + "      env: {A: [x]}\n", "a value is one line of text", 6),
                ("secrets:\n  sources:\n    t:\n      type: file\n", "secrets.sources.t: missing path", 4),
                ("secrets:\n  sources:\n    t:\n      type: file\n      path: x.yaml\n", "an absolute path", 5),
                (c + "    op:\n      type: file\n", "secrets.sources.op: set twice", 6)):
            with self.subTest(msg=msg, text=text):
                self.fails(text, msg, line)

    def test_a_sources_credential_is_never_in_secrets_dir(self):
        """Anything in secrets.dir can be pushed into a guest by a template: a source mustn't read its own credential
        from there, by argv (a word or an option's value), env or a file source's path."""
        d = "/etc/pve/priv/pvebakery/secrets"
        for extra in (f'      argv: [/usr/local/sbin/op, --token-file, {d}/op-token, "{{ref}}"]\n',
                      f'      argv: [/usr/local/sbin/op, "--token-file={d}/op-token", "{{ref}}"]\n',
                      f'      argv: [/usr/local/sbin/op, --token-file, {d}/sub/../op-token, "{{ref}}"]\n',
                      f'      argv: [{d}/op, "{{ref}}"]\n'):
            with self.subTest(extra=extra):
                self.fails("secrets:\n  sources:\n    op:\n      type: command\n" + extra,
                           "secrets.sources.op: " + d)
        self.fails(self.CMD + f"      env: {{OP_TOKEN_FILE: {d}/op-token}}\n", "is in secrets.dir")
        self.fails(f"secrets:\n  sources:\n    t:\n      type: file\n      path: {d}/test.yaml\n", "is in secrets.dir")
        self.fails("secrets:\n  dir: /srv/sec\n  sources:\n    t:\n      type: file\n      path: /srv/sec\n",
                   "/srv/sec is in secrets.dir")
        pk.load_config(self.write(self.CMD.replace('"{ref}"', f'--x, {d}-other/token, "{{ref}}"')))   # beside it: fine

    def test_secrets_dir_is_found_relative_joined_or_through_a_symlink(self):
        """A relative word (the runner's cwd is /), an option joined to its path, and a symlink into secrets.dir."""
        d = "/etc/pve/priv/pvebakery/secrets"
        for word in (f"{d[1:]}/op-token", f"-f{d}/op-token", f"--token:{d}/op-token", f"x={d}", f"./{d}/../secrets/t"):
            with self.subTest(word=word):
                self.fails(f'secrets:\n  sources:\n    op:\n      type: command\n      argv: [/usr/local/sbin/op, '
                           f'"{word}", "{{ref}}"]\n', "is in secrets.dir")
        sdir = os.path.join(self.d, "sec")
        os.makedirs(sdir)
        link = os.path.join(self.d, "creds")
        os.symlink(os.path.join(sdir, "token"), link)
        self.fails(f"secrets:\n  dir: {sdir}\n  sources:\n    t:\n      type: file\n      path: {link}\n",
                   "is in secrets.dir")
        pk.load_config(self.write(f"secrets:\n  dir: {sdir}\n  sources:\n    t:\n      type: file\n      path: "
                                  f"{self.d}/other.yaml\n"))   # beside it: fine


class SourcesTree(bakery.TreeCase):
    """`check` on {source, ref, as} entries: a known source, a safe ref, the name rules; a file source warns."""

    def setUp(self):
        super().setUp()
        bakery.patch(self, "SECRET_SOURCES", {
            "op": {"type": "command", "argv": ["/usr/local/sbin/op", "{ref}"], "timeout": 30, "env": {}},
            "test": {"type": "file", "path": "/etc/pve/priv/pvebakery/sources/t.yaml"}})

    def secrets(self, *sec):
        self.edit("launch-templates/hello.yml", lambda d: d.update(secrets=list(sec)))

    def test_a_source_entry_passes(self):
        self.secrets("app.env", {"from": "deploy/key", "as": "deploy_key"},
                     {"source": "op", "ref": "op://vault/item/password", "as": "db-password"})
        t = pk.check_all(self.root)
        self.assertEqual(pk.file_source_warnings(t), [])
        self.assertEqual(pk.secret_source({"source": "op", "ref": "op://v/i/f", "as": "x"}),
                         ("source", "op", "op://v/i/f", "x"))
        self.assertEqual(pk.secret_source("a"), ("file", "a", "a"))
        self.assertEqual(pk.secret_source({"from": "d/k", "as": "k"}), ("file", "d/k", "k"))

    def test_bad_source_entries(self):
        for entry, msg in (({"source": "vault", "ref": "x", "as": "a"}, "source 'vault' isn't one of"),
                           ({"source": "op", "ref": "-x", "as": "a"}, "a's ref starts with -"),
                           ({"source": "op", "ref": "--help", "as": "a"}, "starts with -"),
                           ({"source": "op", "ref": "x" * 1025, "as": "a"}, "longer than 1024"),
                           ({"source": "op", "ref": "a\nb", "as": "a"}, "control character"),
                           ({"source": "op", "ref": "a\x85b", "as": "a"}, "control character"),
                           ({"source": "op", "ref": 5, "as": "a"}, "must be a string"),
                           ({"source": "op", "ref": "x", "as": "a/b"}, "secrets: names of files"),
                           ({"source": "op", "ref": "x"}, "missing as"),
                           ({"source": "op", "ref": "x", "as": "a", "from": "b"}, "unknown key from"),
                           ({"source": "op", "ref": "x", "as": "lib"}, "lib is named like a directory of code")):
            with self.subTest(entry=entry):
                self.secrets(entry)
                self.fails(msg)
        self.secrets("a", {"source": "op", "ref": "x", "as": "a"})
        self.fails("each name in the guest once")
        self.assertIsNone(pk.secret_source({"source": "op", "ref": "-x", "as": "a"}))

    def test_a_file_source_warns_and_never_fails(self):
        self.secrets({"source": "test", "ref": "a", "as": "a"}, {"source": "test", "ref": "b", "as": "b"})
        t = pk.check_all(self.root)
        self.assertEqual(pk.file_source_warnings(t),
                         ["secrets.sources.test: a file source, for testing only, used by hello"])
        cfg = os.path.join(self.root, "site.yaml")   # `check` itself, with a site config that has the file source
        with open(bakery.SITE_CONFIG, encoding="utf-8") as f, open(cfg, "w", encoding="utf-8") as out:
            out.write(f.read() + "secrets:\n  sources:\n    test:\n      type: file\n"
                                 "      path: /etc/pve/priv/pvebakery/sources/t.yaml\n")
        env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
        p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", cfg, "--root", self.root, "check"],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertIn("warning: secrets.sources.test: a file source, for testing only, used by hello\n", p.stderr)


class Runner(unittest.TestCase):
    """secretsrc's command runner and file source, called as read_secrets is."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.calls = os.path.join(self.d, "calls")
        self.log = Log()

    def source(self, body, name="op", timeout=5, env=None, argv=None):
        """A command source <name> running a sh script <body> (each run appends its arguments to self.calls)."""
        path = os.path.join(self.d, f"{name}.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {self.calls}\n{body}\n')
        os.chmod(path, 0o755)
        spec = {"type": "command", "argv": argv or [path, "{ref}"], "timeout": timeout, "env": env or {}}
        sources = dict(getattr(self, "_sources", {}), **{name: spec})
        self._sources = sources
        bakery.patch(self, "SECRET_SOURCES", sources)
        return path

    def read(self, *entries, name="app", log=None):
        return pk.read_secrets({"name": name, "secrets": list(entries)}, log or self.log)

    def ran(self):
        try:
            with open(self.calls, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def fails(self, *entries, temporary=False, why=""):
        with self.assertRaises(pk.SecretUnavailable) as cm:
            self.read(*entries)
        self.assertEqual(cm.exception.temporary, temporary)
        self.assertIn(why, cm.exception.detail)
        self.assertNotIn(VALUE, str(cm.exception))
        return cm.exception

    def test_the_value_verbatim_and_once_a_run(self):
        self.source(f'printf "{VALUE}\\n"')
        got = self.read({"source": "op", "ref": "op://v/i/f", "as": "a"},
                        {"source": "op", "ref": "op://v/i/f", "as": "b"})
        self.assertEqual(got, {"a": VALUE + "\n", "b": VALUE + "\n"}, "nothing trimmed")
        self.assertEqual(self.ran(), ["op://v/i/f"], "one call per ref per run")
        self.read({"source": "op", "ref": "op://v/i/f", "as": "a"})
        self.assertEqual(len(self.ran()), 1, "the same run's memo")
        self.read({"source": "op", "ref": "op://v/i/f", "as": "a"}, log=Log())
        self.assertEqual(len(self.ran()), 2, "a new run reads it again")
        self.assertIn("app: secret a resolved (op)", self.log.lines)
        self.assertFalse(any(VALUE in x for x in self.log.lines))

    def test_fields_are_filled_in_one_pass_and_guest_reads_are_per_guest(self):
        path = os.path.join(self.d, "op.sh")   # source() writes it there
        self.source('printf "%s|%s" "$1" "$2"', argv=[path, "{guest}", "{ref}"])
        self.assertEqual(self.read({"source": "op", "ref": "x{guest}", "as": "a"}), {"a": "app|x{guest}"},
                         "a ref's own {guest} stays as it is")
        self.read({"source": "op", "ref": "x{guest}", "as": "a"}, name="web")
        self.assertEqual(self.ran(), ["app x{guest}", "web x{guest}"], "{guest}: each guest's read its own")

    def test_failures_are_permanent_or_temporary(self):
        for body, why, temporary in (("echo oops >&2; exit 1", "exit 1; the journal has its stderr", False),
                                     ("exit 3", "exit 3", False),
                                     ("exit 75", "exit 75 (try again)", True),
                                     ("true", "empty output", False),
                                     ("printf '\\377\\376'", "not UTF-8", False),
                                     ("head -c 61441 /dev/zero | tr '\\0' a", "more than 60 KiB", False),
                                     ("kill -9 $$", "killed by signal 9", False)):
            with self.subTest(body=body):
                self.setUp()
                self.source(body)
                self.fails({"source": "op", "ref": "r", "as": "a"}, temporary=temporary, why=why)
        self.setUp()
        self.source("head -c 61440 /dev/zero | tr '\\0' a")
        self.assertEqual(len(self.read({"source": "op", "ref": "r", "as": "a"})["a"]), 61440, "60 KiB exactly: fine")

    def test_stderr_goes_to_the_journal_only_its_last_three_lines(self):
        self.source("printf 'l1\\nl2\\nl3\\nl4\\n' >&2; exit 2")
        e = self.fails({"source": "op", "ref": "r", "as": "a"}, why="exit 2")
        self.assertNotIn("l4", e.detail)
        self.assertEqual([x for x in self.log.lines if x.startswith("secret source op: ")],
                         ["secret source op: l2", "secret source op: l3", "secret source op: l4"])

    def test_a_fixed_environment_and_directory(self):
        self.source('env; printf "cwd=%s\\n" "$(pwd)"', env={"AWS_CONFIG_FILE": "/x/config"})
        with mock.patch.dict(os.environ, {"LEAKY_PARENT_VAR": "x"}):
            out = self.read({"source": "op", "ref": "r", "as": "a"})["a"]
        lines = out.splitlines()
        for want in ("HOME=/root", "LANG=C.UTF-8", "AWS_CONFIG_FILE=/x/config", "cwd=/",
                     "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"):
            self.assertIn(want, lines)
        self.assertFalse(any(x.startswith(("LEAKY_PARENT_VAR=", "PVEBAKERY_")) for x in lines), "nothing inherited")

    def test_a_timeout_kills_the_whole_group_and_skips_the_source_for_the_run(self):
        pidfile = os.path.join(self.d, "pid")
        self.source(f"sleep 60 & echo $! > {pidfile}; wait", timeout=1)
        entries = [{"source": "op", "ref": f"r{i}", "as": f"s{i}"} for i in range(40)]
        t = time.monotonic()
        self.fails(*entries, temporary=True, why="no answer in 1 s")
        for i in range(1, 40):   # each guest reads its own: the rest fail at once, never run
            self.fails(entries[i], temporary=True, why="skipped: it didn't answer earlier in this run")
        self.assertLess(time.monotonic() - t, 10, "one timeout, not 40")
        self.assertEqual(self.ran(), ["r0"])
        with open(pidfile, encoding="utf-8") as f:
            pid = int(f.read())
        for _ in range(50):   # reparented and reaped, or a zombie at worst: never still running
            try:
                with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                    if f.read().split(")")[-1].split()[0] == "Z":
                        break
            except FileNotFoundError:
                break
            time.sleep(0.1)
        else:
            self.fail("the wrapper's child outlived the timeout")

    def test_a_helper_left_holding_the_pipes_doesnt_make_an_answer_a_timeout(self):
        """The command has ended: its own exit is the answer, whatever it left running with its output open."""
        self.source(f'sleep 40 &\nprintf "{VALUE}"', timeout=30)
        t = time.monotonic()
        got = None
        try:
            got = self.read({"source": "op", "ref": "r", "as": "a"})
        except pk.SecretUnavailable as e:
            self.fail(f"after {time.monotonic() - t:.0f} s: {e.detail}")
        self.assertEqual(got, {"a": VALUE})
        self.assertLess(time.monotonic() - t, 15, "not the whole timeout")
        self.setUp()
        self.source(f'sleep 40 &\nprintf "{VALUE}"', timeout=1)   # less than the 2 s of silence left
        self.assertEqual(self.read({"source": "op", "ref": "r", "as": "a"}), {"a": VALUE})
        self.setUp()
        self.source("sleep 40 &\nexit 3", timeout=10)
        self.fails({"source": "op", "ref": "r", "as": "a"}, why="exit 3")

    def test_what_a_child_still_writes_after_the_command_ended_is_kept(self):
        """A filter the command didn't wait for: its output comes a little after the exit, in more than one piece."""
        self.source("(for i in 1 2 3; do sleep 0.4; printf $i; done) &\nprintf 0", timeout=20)
        self.assertEqual(self.read({"source": "op", "ref": "r", "as": "a"}), {"a": "0123"})

    def test_a_command_that_closes_its_output_and_runs_on_times_out(self):
        self.source(f'printf "{VALUE}"; exec >&- 2>&-; sleep 40', timeout=1)
        t = time.monotonic()
        self.fails({"source": "op", "ref": "r", "as": "a"}, temporary=True, why="no answer in 1 s")
        self.assertLess(time.monotonic() - t, 15)

    def test_a_child_still_writing_at_the_timeout_is_no_answer(self):
        """What came until then may be part of a value: never taken for it."""
        self.source("(while printf x; do sleep 0.2; done) &\nprintf 0", timeout=2)
        self.fails({"source": "op", "ref": "r", "as": "a"}, temporary=True, why="no answer in 2 s")

    def test_the_group_is_killed_before_its_leader_is_reaped(self):
        """Once it's reaped its pid, the group's id, can be another process's."""
        self.source(f'printf "{VALUE}"')
        real, reaped = os.killpg, []

        def killpg(pgid, sig):
            try:
                os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                reaped.append(False)
            except ChildProcessError:
                reaped.append(True)
            return real(pgid, sig)
        with mock.patch.object(os, "killpg", killpg):
            self.assertEqual(self.read({"source": "op", "ref": "r", "as": "a"}), {"a": VALUE})
        self.assertEqual(reaped, [False])

    def test_a_source_not_in_the_config_or_a_bad_ref_at_run_time(self):
        self.source("printf x")
        self.fails({"source": "vault", "ref": "r", "as": "a"}, why="not in pvebakery.yaml's secrets.sources")
        with mock.patch.object(pk.module("schema"), "secret_source", lambda s: ("source", "op", "-rf", "a")):
            self.fails({"source": "op", "ref": "-rf", "as": "a"}, why="starts with -")
        self.assertEqual(self.ran(), [])

    def test_anything_unexpected_in_a_read_is_a_permanent_failure_naming_its_type(self):
        self.source("printf x")
        sel = mock.patch.object(pk.module("secretsrc").selectors, "DefaultSelector",
                                side_effect=OSError(f"bad {VALUE}"))
        with sel:
            e = self.fails({"source": "op", "ref": "r", "as": "a"}, why="not read (OSError)")
        self.assertNotIn(VALUE, e.detail)

    def test_a_stop_during_a_read_ends_the_run_and_isnt_kept(self):
        self.source("printf x")
        stop = mock.patch.object(pk.module("secretsrc"), "_command_value",
                                 side_effect=pk.BuildFailed("stopped", "stop", "systemd stopped the run"))
        with stop, self.assertRaises(pk.BuildFailed) as cm:
            self.read({"source": "op", "ref": "r", "as": "a"})
        self.assertNotIsInstance(cm.exception, pk.SecretUnavailable)
        self.assertEqual(cm.exception.stage, "stopped")
        self.assertEqual(self.read({"source": "op", "ref": "r", "as": "a"}), {"a": "x"}, "nothing memoised")

    def test_anything_unexpected_is_its_type_only(self):
        self.source("printf x")
        boom = mock.patch.object(pk.module("secretsrc"), "_command_value",
                                 side_effect=ValueError(f"bad value {VALUE}"))
        with boom, self.assertRaises(pk.SecretUnavailable) as cm:
            self.read({"source": "op", "ref": "r", "as": "a"})
        self.assertEqual(cm.exception.detail, "app: secret a: source op, ref r: not read (ValueError); nothing changed")
        self.assertFalse(cm.exception.temporary)
        self.assertNotIn(VALUE, str(cm.exception))
        self.assertFalse(any(VALUE in x for x in self.log.lines))

    # ---- the file source ------------------------------------------------------------------------------------------

    def file_source(self, text, mode=0o600, raw=None):
        path = os.path.join(self.d, "test-secrets.yaml")
        with open(path, "wb") as f:
            f.write(raw if raw is not None else text.encode("utf-8"))
        os.chmod(path, mode)
        bakery.patch(self, "SECRET_SOURCES", {"op": {"type": "file", "path": path}})
        return path

    def test_a_file_source(self):
        self.file_source(f'"op://v/i/password": {VALUE}\n"op://v/i/app.env": |\n  A=1\n  B=2\n')
        got = self.read({"source": "op", "ref": "op://v/i/password", "as": "pw"},
                        {"source": "op", "ref": "op://v/i/app.env", "as": "app.env"})
        self.assertEqual(got, {"pw": VALUE, "app.env": "A=1\nB=2\n"})
        self.assertIn("app: secret pw from file source op (testing only)", self.log.lines)
        self.assertEqual(pk.file_sources_used(self.log, "app"), ["op"])

    def test_a_bad_file_source_is_permanent_and_never_quotes_the_file(self):
        for text, why, kw in (
                ("other: x\n", "not in ", {}),
                (f"r: {VALUE}\n", "is open to group or others", {"mode": 0o640}),
                (f"r: {VALUE}\n", "is open to group or others", {"mode": 0o620}),
                (f"r: {VALUE}\nr: {VALUE}\n", ":2: a ref twice", {}),
                (f"a: &x {VALUE}\nr: *x\n", ":2: not YAML", {}),
                (f"r: [{VALUE}\n", ": not YAML", {}),
                (f"r: {VALUE}\n---\nr: x\n", "not YAML", {}),
                ("r: 5\n", ":1: its value isn't a string", {}),
                ("r: ''\n", ":1: an empty value", {}),
                (f"- {VALUE}\n", "isn't a mapping", {}),
                ("r: a\x02b\n", ": not YAML: a character YAML doesn't allow", {}),
                ("r: !!int x\n", ": not YAML: a tagged value it can't read", {}),
                ("!!float y: v\nr: x\n", ": not YAML: a tagged value it can't read", {}),
                ("r: " + "[" * 2000 + "]" * 2000 + "\n", ": not YAML: nested too deeply", {}),
                ("", "isn't UTF-8", {"raw": b"r: \xff\n"})):
            with self.subTest(why=why):
                self.setUp()
                path = self.file_source(text, **kw)
                e = self.fails({"source": "op", "ref": "r", "as": "a"}, why=why)
                self.assertIn(path, e.detail)
        self.setUp()
        self.file_source("r: " + "a" * 61441 + "\n")
        self.fails({"source": "op", "ref": "r", "as": "a"}, why="more than 60 KiB")
        self.setUp()
        bakery.patch(self, "SECRET_SOURCES", {"op": {"type": "file", "path": os.path.join(self.d, "none.yaml")}})
        self.fails({"source": "op", "ref": "r", "as": "a"}, why="not read (FileNotFoundError)")


class SecretSourceTest(unittest.TestCase):
    """pvebakery secret-source test: one read as a resolve's, reported without the value; nothing else written."""

    setUp, source, ran = Runner.setUp, Runner.source, Runner.ran

    def cli(self, *argv):
        """pvebakery secret-source test <argv>: (exit status, stdout and stderr), with syslog's lines in
        self.journal."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pk.module("secretsrc").syslog, "syslog") as sl, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = pk.main(["secret-source", "test", *argv])
        self.journal = [c.args[1] for c in sl.call_args_list]
        return rc, out.getvalue() + err.getvalue()

    def assert_nothing_leaks(self, out):
        """The known value in none of: the terminal, the journal, the command lines, any file written."""
        self.assertNotIn(VALUE, out)
        self.assertNotIn(VALUE, "\n".join(self.journal))
        self.assertNotIn(VALUE, "\n".join(self.ran()), "never on a command line")
        for root, _, files in os.walk(self.d):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    if not f.endswith((".sh", ".yaml")):   # the stub and the file source hold it on purpose
                        self.assertNotIn(VALUE.encode(), fh.read(), f)

    def test_ok_says_the_length_and_warns_of_a_trailing_newline(self):
        self.source(f'echo progress >&2; printf "{VALUE}\\n"')
        rc, out = self.cli("op", "op://v/i/f")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"^secret source op, ref op://v/i/f: ok in \d+\.\d s of its 5 s timeout: a value of 24 "
                              r"bytes, UTF-8, not shown\nwarning: the value ends in a newline")
        self.assertEqual(self.ran(), ["op://v/i/f"], "read once")
        self.assertEqual(self.journal, ["secret source op: progress"], "stderr to the journal, not the terminal")
        self.assert_nothing_leaks(out)
        self.source(f'printf "{VALUE}"')
        rc, out = self.cli("op", "r")
        self.assertEqual(rc, 0)
        self.assertIn("a value of 23 bytes", out)
        self.assertNotIn("warning", out)
        self.assert_nothing_leaks(out)

    def test_failures_say_their_class_and_sanitised_reason(self):
        for body, rc, why in ((f'echo "{VALUE}"; echo "bad {VALUE}" >&2; exit 1',
                               1, r"permanent failure after [\d.]+ s of its 5 s timeout: exit 1; the journal has its "
                                  r"stderr$"),
                              ("exit 75", 75, r"temporary failure after [\d.]+ s of its 5 s timeout: exit 75 \(try"),
                              ("true", 1, r"permanent failure after [\d.]+ s of its 5 s timeout: empty output$"),
                              ("printf '\\377'", 1, r"permanent failure after .*: not UTF-8$")):
            with self.subTest(body=body):
                self.setUp()
                self.source(body)
                got, out = self.cli("op", "r")
                self.assertEqual(got, rc)
                self.assertRegex(out.strip(), r"^secret source op, ref r: " + why)
                self.assertNotIn(VALUE, out)
                self.assertFalse(any(VALUE in x for x in self.journal if not x.startswith("secret source op: bad")))
        self.setUp()
        self.source(f'echo "{VALUE}"; sleep 30', timeout=1)
        rc, out = self.cli("op", "r")
        self.assertEqual(rc, 75)
        self.assertIn("temporary failure after 1.", out)
        self.assertIn("no answer in 1 s", out)
        self.assert_nothing_leaks(out)

    def test_the_call_wrong_a_bad_ref_or_the_guest(self):
        path = self.source('printf "%s" "$1"')
        self.assertEqual(self.cli("vault", "r")[0], 2)
        self.assertIn("not in pvebakery.yaml's secrets.sources (known: op)", self.cli("vault", "r")[1])
        self.assertEqual(pk.try_source("op", "-rf", out=lambda x: None), 1, "refused as a resolve refuses it")
        self.assertEqual(self.ran(), [])
        self.source('printf "%s" "$1"', argv=[path, "{guest}", "{ref}"])
        rc, out = self.cli("op", "r")
        self.assertEqual(rc, 2)
        self.assertIn("give --guest", out)
        self.assertEqual(self.cli("op", "r", "--guest", "web")[0], 0)
        self.assertEqual(self.ran(), ["web r"])

    def test_a_file_source(self):
        path = os.path.join(self.d, "test.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'r: "{VALUE}"\n')
        os.chmod(path, 0o600)
        bakery.patch(self, "SECRET_SOURCES", {"t": {"type": "file", "path": path}})
        rc, out = self.cli("t", "r")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"^file source t \(testing only\), ref r: ok in \d+\.\d s: a value of 23 bytes")
        self.assert_nothing_leaks(out)
        os.chmod(path, 0o644)
        rc, out = self.cli("t", "r")
        self.assertEqual(rc, 1)
        self.assertIn("is open to group or others", out)

    def test_anything_unexpected_is_its_type_only_and_a_stop_passes(self):
        self.source("printf x")
        with mock.patch.object(pk.module("secretsrc").selectors, "DefaultSelector",
                               side_effect=OSError(f"bad {VALUE}")):
            rc, out = self.cli("op", "r")
        self.assertEqual(rc, 1)
        self.assertIn("permanent failure after", out)
        self.assertIn("not read (OSError)", out)
        self.assert_nothing_leaks(out)
        stop = mock.patch.object(pk.module("secretsrc"), "_command_value",
                                 side_effect=pk.BuildFailed("stopped", "stop", "systemd stopped the run"))
        with stop, self.assertRaises(pk.BuildFailed) as cm:
            pk.try_source("op", "r", out=lambda x: None, log=Log())
        self.assertEqual(cm.exception.stage, "stopped")

    def test_a_sigterm_unwinds_and_kills_the_whole_group(self):
        """A stop (or a closed ssh session's SIGHUP) ends pvebakery through the runner's finally, so the command's
        own session dies with it; the CLI's handlers are put back afterwards."""
        pidfile = os.path.join(self.d, "pid")
        # The stop once the runner reads (a signal inside Popen itself, before the runner's try, isn't covered).
        self.source(f"sleep 60 & echo $! > {pidfile}; sleep 0.5; kill -TERM $PPID; wait", timeout=30)
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
        t = time.monotonic()
        with self.assertRaises(SystemExit) as cm:
            self.cli("op", "r")
        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertLess(time.monotonic() - t, 10, "not left to the timeout")
        self.assertEqual((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)), before)
        with open(pidfile, encoding="utf-8") as f:
            pid = int(f.read())
        for _ in range(50):   # reparented and reaped, or a zombie at worst: never still running
            try:
                with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                    if f.read().split(")")[-1].split()[0] == "Z":
                        break
            except FileNotFoundError:
                break
            time.sleep(0.1)
        else:
            self.fail("the command's child outlived the stop")


class ReportSources(unittest.TestCase):
    """report_sources never fails the run, except for a stop, which must end it."""

    def test_a_stop_passes_and_anything_else_is_its_type(self):
        log = Log()
        pk.source_run(log).stats["op"] = {"refs": 1, "failed": 0, "temporary": 0, "seconds": 0.1}
        with mock.patch.object(pk.module("pipeline"), "metrics", side_effect=OSError(f"bad {VALUE}")):
            pk.report_sources(log, bakery.NOW)
        self.assertEqual(log.lines[-1], "secret sources: not reported (OSError)")
        stop = pk.BuildFailed("stopped", "stop", "systemd stopped the run")
        with mock.patch.object(pk.module("pipeline"), "metrics", side_effect=stop), \
                self.assertRaises(pk.BuildFailed) as cm:
            pk.report_sources(log, bakery.NOW)
        self.assertEqual(cm.exception.stage, "stopped")


class SourcesRefresh(bakery.RefreshBase):
    """A refresh with sourced secrets on the stub cluster: the value reaches the guest, a failure changes nothing and
    warns once a day, the run's metrics line, and the leak grep."""

    def setUp(self):
        super().setUp()
        self.src = tempfile.mkdtemp()   # outside self.d: the leak grep walks all of that
        self.addCleanup(shutil.rmtree, self.src)
        self.enable("hello")

    def command(self, body):
        path = os.path.join(self.src, "op.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\n{body}\n")
        os.chmod(path, 0o755)
        self.patch("SECRET_SOURCES", {"op": {"type": "command", "argv": [path, "{ref}"], "timeout": 2, "env": {}}})
        self.tree["launch-templates"]["hello"]["secrets"] = [{"source": "op", "ref": "op://v/i/f", "as": "db-password"}]

    def metrics(self):
        with open(os.path.join(pk.LOGS, "metrics.jsonl"), encoding="utf-8") as f:
            return [json.loads(x) for x in f if '"secret-source"' in x]

    def test_a_sourced_secret_reaches_the_guest(self):
        self.command(f'printf "%s" "{VALUE}" ; echo "read $1" >&2')
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.node()["files"]["/etc/pvebakery/secrets/db-password"], VALUE)
        self.assertIn("hello: secret db-password resolved (op)", out)
        self.assertIn("secret source op: read op://v/i/f", out, "stderr to the journal")
        self.assertIn("secret source op: 1 refs, 0 failed", out)
        m = self.metrics()
        self.assertEqual([(x["source"], x["refs"], x["failed"], x["temporary"]) for x in m], [("op", 1, 0, 0)])
        self.assert_no_leak(out)

    def test_a_file_sources_check_mark_says_testing_only(self):
        path = os.path.join(self.src, "t.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"r: {VALUE}\n")
        os.chmod(path, 0o600)
        self.patch("SECRET_SOURCES", {"test": {"type": "file", "path": path}})
        self.tree["launch-templates"]["hello"]["secrets"] = [{"source": "test", "ref": "r", "as": "pw"}]
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        ok = [t for a, t in self.posts if not a and t.endswith("; secrets from file source test: testing only")]
        self.assertEqual(len(ok), 1, self.posts)
        self.assertFalse(ok[0].startswith(":white_check_mark: image "), "the refresh's ✅, not the build's")
        self.assert_no_leak(out)

    def test_a_permanent_failure_changes_nothing_and_warns_once_a_day(self):
        self.command(f'printf "%s" "{VALUE}"')
        self.run_it()
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.command(f'echo "no such item; not {VALUE}" >&2; exit 1')
        before = len(self.calls())
        rc, out = self.run_it()
        warned = [t for a, t in self.posts if a and "guest hello not refreshed" in t]
        self.assertEqual(warned, [":warning: guest hello not refreshed: hello: secret db-password: source op, ref "
                                  "op://v/i/f: exit 1; the journal has its stderr; nothing changed. The guest that ran "
                                  "before still runs. Retried each run."])
        self.assertFalse([t for a, t in self.posts if t.startswith(":x: guest hello")], "never a ❌ on its own")
        self.assertNotIn("hello", self.holds(), "never held")
        self.assertEqual(self.guests()["hello"]["active"], 9001)
        self.assertIsNone(self.vm(9002), "nothing made")
        self.assertFalse([c for c in self.calls()[before:].splitlines()
                          if "/qemu/9001/status/" in c and not c.startswith("pvesh get ")], "the guest untouched")
        self.run_it()
        self.assertEqual(len([t for a, t in self.posts if a and "guest hello not refreshed" in t]), 1, "once a day")
        self.assert_no_leak(out, stderr_ok=True)
        self.command(f'printf "%s" "{VALUE}"')   # fixed in the manager: a later failure the same day posts again
        self.run_it()
        self.command("exit 1")
        self.run_it()
        self.assertEqual(len([t for a, t in self.posts if a and "guest hello not refreshed" in t]), 2)

    def test_a_permanent_failure_beside_a_stopped_guest_says_its_stopped(self):
        self.command(f'printf "%s" "{VALUE}"')
        self.run_it()
        st = self.node()
        st["vms"]["9001"]["status"] = "stopped"
        self.node(st)
        self.command("exit 1")
        self.run_it()
        warned = [t for a, t in self.posts if a and "guest hello not refreshed" in t]
        self.assertEqual(len(warned), 1, self.posts)
        self.assertIn("nothing changed. The guest that ran before, VM 9001, is stopped. Retried each run.", warned[0])

    def test_a_permanent_failure_on_a_first_launch_claims_no_guest(self):
        self.command("exit 1")
        self.run_it()
        warned = [t for a, t in self.posts if a and "guest hello not refreshed" in t]
        self.assertEqual(len(warned), 1, self.posts)
        self.assertNotIn("still runs", warned[0])
        self.assertIsNone(self.vm(9001), "nothing made")

    def test_a_source_thats_down_warns_once_naming_the_guests(self):
        self.command("exit 75")
        rc, out = self.run_it()
        warned = [t for a, t in self.posts if a and "secret source op" in t]
        self.assertEqual(warned, [":warning: secret source op unavailable: hello not refreshed; "
                                  "retried each run"])
        self.assertFalse([t for a, t in self.posts if "guest hello not refreshed" in t], "one per source, not guest")
        self.assertEqual([(x["refs"], x["failed"], x["temporary"]) for x in self.metrics()], [(1, 1, 1)])
        self.run_it()
        self.assertEqual(len([t for a, t in self.posts if a and "secret source op" in t]), 1, "once a day")
        self.assertIsNone(self.vm(9001), "nothing made")

    def assert_no_leak(self, out, stderr_ok=False):
        """The known value in none of: the journal (<out>), the notifications, and every file under the stub's
        directory (metrics.jsonl, the run directories' logs, state.json, backoff.json, holds.json, guests.json,
        daily.json) but the stub node's own state, which plays the guests' disks."""
        if not stderr_ok:
            self.assertNotIn(VALUE, out)
        else:   # the test's own stderr line names it on purpose: only there
            self.assertNotIn(VALUE, "\n".join(x for x in out.splitlines() if not x.startswith("secret source op: ")))
        self.assertNotIn(VALUE, "".join(t for _, t in self.posts))
        self.assertNotIn(VALUE, "\n".join(self.calls()), "never on a command line")
        for root, _, files in os.walk(self.d):
            for f in files:
                path = os.path.join(root, f)
                if path == self.stub.state_file:
                    continue
                with open(path, "rb") as fh:
                    self.assertNotIn(VALUE.encode(), fh.read(), path)


if __name__ == "__main__":
    unittest.main()
