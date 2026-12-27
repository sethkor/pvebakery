"""The site config (pvebakery.yaml, lib/pvebakery/config.py's CONFIG): the public defaults, examples/pvebakery.yaml
saying exactly those (and naming every key), strict loading, where the file comes from (--config, $PVEBAKERY_CONFIG),
the constants made from it at import, the PVEBAKERY_* overrides, the runner rule (runner.node or runner.check), the
notification backends, the hooks and the timezone."""
import datetime
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import bakery
import yaml
from bakery import pk

EXAMPLE = os.path.join(bakery.REPO, "examples", "pvebakery.yaml")

# The public defaults. A change here is a change for every site that leaves the key out.
DEFAULTS = {
    "tree": "/etc/pvebakery/tree",
    "storage.dataset": "rpool/pvebakery", "storage.base": None, "storage.quota": "50G", "storage.pve_id": "pvebakery",
    "storage.disk": "local-zfs",
    "state.dir": "/etc/pve/priv/pvebakery/lib", "state.records": "/etc/pve/priv/pvebakery",
    "secrets.dir": "/etc/pve/priv/pvebakery/secrets", "secrets.sources": {},
    "naming.image_prefix": "img", "naming.note_prefix": "pvebakery", "naming.tags.build": "pvebakery-build",
    "naming.tags.guest": "pvebakery-guest", "naming.tags.template": "pvebakery-template",
    "naming.snippet": "pvebakery-user.yml", "naming.component_dir": "/tmp/pvebakery-components",
    "naming.user_agent": "pvebakery",
    "naming.temp_suffix": ".pvebakery-new", "naming.host_key_dropin": "pvebakery-host-key.conf",
    "naming.seal_dropin": "zz-pvebakery-seal.conf", "naming.data_label": "pvebakery-data",
    "naming.created_marker": ".pvebakery-created", "naming.baseline_header": "pvebakery",
    "naming.unit_prefix": "pvebakery",
    "naming.instance_prefix": "bake", "naming.log_prefix": "pvebakery",
    "guest.config_dir": "/etc/pvebakery", "guest.secrets_dir": "/etc/pvebakery/secrets",
    "guest.test_secrets_dir": "/run/pvebakery/secrets",
    "timezone": None,
    "refresh.replicate_schedule": "*/15", "warn.source_down_days": 2, "warn.image_max_days": 35,
    "jobs.max_minutes": 240, "jobs.max_builds": 1,
    "runner.node": None, "runner.check": None, "runner.no_line": None,
    "notify.backend": "none", "notify.slack.dir": "/etc/pvebakery", "notify.slack.webhook_file": "slack-webhook",
    "notify.slack.alerts_webhook_file": "slack-webhook-alerts", "notify.command": None,
    "hooks.after_readback": None, "hooks.export_journal": None, "hooks.prune_journals": None,
    "hooks.archive": None, "hooks.restore": None,
    "hints.refresh": "pvebakery refresh {name}", "hints.refresh_force": "pvebakery refresh --force {name}",
    "hints.redeploy": "run hooks.after_readback again",
    "hints.ha_stop": "ha-manager set vm:{vmid} --state stopped",
    "sources": {},
}
# The sources examples/pvebakery.yaml declares (and tests/fixtures/pvebakery.yaml, for the fixture tree)
EXAMPLE_SOURCES = {"github-runner": {"type": "github-release", "repo": "actions/runner",
                                     "asset": "actions-runner-linux-x64-{version}.tar.gz", "notes_sha": "linux-x64"},
                   "labgate": {"type": "github-release", "repo": "sethkor/labgate",
                               "asset": "labgate-v{version}.tar.gz", "notes_sha": None},
                   "claude-code-stable": {"type": "apt", "package": "claude-code",
                                          "index": "https://downloads.claude.ai/claude-code/apt/stable/dists/stable/"
                                                   "main/binary-amd64/Packages"}}


class ConfigBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def write(self, text, name="pvebakery.yaml"):
        path = os.path.join(self.d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def script(self, name, body):
        path = self.write("#!/bin/sh\n" + body, name)
        os.chmod(path, 0o755)
        return path

    def fresh(self, text="", env=None):
        """pvebakery imported again with <text> as its config ($PVEBAKERY_CONFIG; empty: every default) and <env> (no
        other PVEBAKERY_ variables): its constants are made at import."""
        environ = {k: v for k, v in os.environ.items() if not k.startswith("PVEBAKERY_")}
        environ.update(env or {})
        environ["PVEBAKERY_CONFIG"] = self.write(text, "fresh.yaml")
        with mock.patch.dict(os.environ, environ, clear=True):
            return bakery.load("pk_config")

    def fails(self, text, msg, line=None):
        with self.assertRaises(pk.ConfigError) as cm:
            pk.load_config(self.write(text))
        self.assertIn(msg, str(cm.exception))
        if line:
            self.assertIn(f"pvebakery.yaml:{line}:", str(cm.exception))


class Config(ConfigBase):
    def test_the_defaults_are_the_public_ones(self):
        self.assertEqual(DEFAULTS, pk.load_config(None))
        self.assertEqual(DEFAULTS, pk.config_env(pk.load_config(None), {}), "no environment: nothing overridden")
        self.assertEqual({k: v for k, (v, _) in pk.CONFIG.items()}, {k: v for k, v in DEFAULTS.items()
                                                                       if k != "guest.secrets_dir"},
                         "every key but the derived guest.secrets_dir (<config_dir>/secrets)")

    def test_the_example_says_the_defaults(self):
        """examples/pvebakery.yaml loads, and is the defaults written out but for runner.node, which has none, and the
        sources the example trees resolve: so the example can never drift from the loader."""
        self.assertEqual(dict(DEFAULTS, **{"runner.node": "node1", "sources": EXAMPLE_SOURCES}), pk.load_config(EXAMPLE))
        self.assertEqual(dict(DEFAULTS, sources=EXAMPLE_SOURCES), pk.load_config(bakery.SITE_CONFIG),
                         "the tests' site config: the defaults and the example's sources")

    def test_the_example_names_every_key(self):
        with open(EXAMPLE, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        for key in pk.CONFIG:
            d = doc
            for part in key.split("."):
                self.assertIsInstance(d, dict, key)
                self.assertIn(part, d, f"{key} isn't in examples/pvebakery.yaml")
                d = d[part]

    def test_the_defaults_make_these_constants(self):
        m = self.fresh()
        self.assertEqual(os.path.join(self.d, "fresh.yaml"), m.CONFIG_FILE)
        self.assertEqual(("rpool/pvebakery", "rpool", "/rpool/pvebakery", "/rpool/pvebakery/store"),
                         (m.DATASET, m.POOL, m.BASE, m.STORE))
        self.assertEqual(("/rpool/pvebakery/store", "/rpool/pvebakery/lib", "/rpool/pvebakery/log"), m.MOUNTS)
        self.assertEqual(("50G", "pvebakery", "local-zfs"), (m.QUOTA, m.STORAGE, m.DISK_STORAGE))
        self.assertEqual("/etc/pvebakery/tree", m.TREE)
        self.assertEqual("/etc/pve/priv/pvebakery/lib", m.CLUSTER_LIB)
        self.assertEqual("/etc/pve/priv/pvebakery/lib/state.json", m.STATE)
        self.assertEqual("/etc/pve/priv/pvebakery", m.CLUSTER_RECORDS)
        self.assertEqual("/etc/pve/priv/pvebakery/secrets", m.SECRETS_DIR)
        self.assertEqual("pvebakery:snippets/pvebakery-user.yml", m.SNIPPET)
        self.assertEqual(("pvebakery-build", "pvebakery-guest", "pvebakery-template"),
                         (m.TAG, m.GUEST_TAG, m.TEMPLATE_TAG))
        self.assertEqual(r"pvebakery-image: (img-[a-z0-9][a-z0-9.-]*)", m.NOTE_IMAGE.pattern)
        self.assertEqual(r"^pvebakery-rollback: (\S+) on (\S+)$", m.NOTE_ROLLBACK.pattern)
        self.assertTrue(m.IMAGE_RE.fullmatch("img-hello-1.0.0-3.qcow2"))
        self.assertEqual("pvebakery-image: img-hello-1.0.0-3\npvebakery-rollback: v on node2",
                         m.image_note("img-hello-1.0.0-3.tar.zst", ("v", "node2")))
        self.assertEqual((None, (), None), (m.RUNNER_NODE, m.RUNNER_CHECK, m.NOT_RUNNER))
        self.assertEqual(((), (), ()), (m.AFTER_READBACK, m.JOURNAL_EXPORT, m.JOURNAL_PRUNE))
        self.assertEqual("/etc/pvebakery", m.WEBHOOKS)
        self.assertEqual(("none", "slack-webhook", "slack-webhook-alerts", ()),
                         (m.NOTIFY, m.WEBHOOK_FILE, m.ALERTS_WEBHOOK_FILE, m.NOTIFY_COMMAND))
        self.assertEqual(("*/15", 2, 35, None), (m.REPLICATE_SCHEDULE, m.SOURCE_DOWN_DAYS, m.IMAGE_MAX_DAYS, m.TZ))
        self.assertEqual("/tmp/pvebakery-components", m.COMPONENT_DIR)
        self.assertEqual("pvebakery", m.USER_AGENT)
        self.assertEqual("pvebakery refresh web", m.hint("refresh", name="web"))
        self.assertEqual("ha-manager set vm:777 --state stopped", m.hint("ha_stop", vmid=777))

    def test_env_overrides(self):
        """PVEBAKERY_<name> wins over the file (CONFIG_ENV's keys, the runner's, and the tools' and paths' the tests
        point elsewhere); a key the environment doesn't name keeps the file's value."""
        m = self.fresh("storage:\n  base: /from-file\nstate:\n  dir: /file-lib\n",
                       env={"PVEBAKERY_BASE": "/b", "PVEBAKERY_RECORDS_DIR": "/c", "PVEBAKERY_SECRETS_DIR": "/s",
                            "PVEBAKERY_WEBHOOKS": "/w", "PVEBAKERY_ROOT": "/t", "PVEBAKERY_QM": "/q",
                            "PVEBAKERY_LIB": "/lib", "PVEBAKERY_STATE": "/st.json", "PVEBAKERY_GUESTS": "/g.json",
                            "PVEBAKERY_SSH": "/ssh", "PVEBAKERY_SYSTEMD_RUN": "/sr",
                            "PVEBAKERY_RUNNER_CHECK": "/x/leader --am-i"})
        self.assertEqual(("/b", "/b/store", "/file-lib", "/c", "/s", "/w", "/t"),
                         (m.BASE, m.STORE, m.CLUSTER_LIB, m.CLUSTER_RECORDS, m.SECRETS_DIR, m.WEBHOOKS, m.TREE))
        self.assertEqual(("/q", "/lib", "/st.json", "/g.json", "/ssh", "/sr"),
                         (m.QM, m.LIB, m.STATE, m.GUESTS, m.SSH, m.SYSTEMD_RUN))
        self.assertEqual(("/x/leader", "--am-i"), m.RUNNER_CHECK)
        self.assertEqual("/from-file", self.fresh("storage:\n  base: /from-file\n").BASE)
        self.assertEqual("/new-lib/state.json", self.fresh(env={"PVEBAKERY_STATE_DIR": "/new-lib"}).STATE)
        self.assertEqual((), self.fresh(env={"PVEBAKERY_RUNNER_CHECK": ""}).RUNNER_CHECK, "empty: no check")
        self.assertEqual((), self.fresh(env={"PVEBAKERY_MOUNTS": ""}).MOUNTS)
        n = self.fresh("runner: {node: node2}\n", env={"PVEBAKERY_RUNNER_NODE": "node1"})
        self.assertEqual("node1", n.RUNNER_NODE)
        self.assertIsNone(self.fresh("runner: {node: node2}\n", env={"PVEBAKERY_RUNNER_NODE": ""}).RUNNER_NODE)

    def test_config_env(self):
        cfg = pk.load_config(None)
        out = pk.config_env(cfg, {"PVEBAKERY_BASE": "/b", "PVEBAKERY_RUNNER_CHECK": "/x/leader 'a b'",
                                  "PVEBAKERY_RUNNER_NODE": "node3", "PVEBAKERY_OTHER": "ignored"})
        self.assertEqual(("/b", ["/x/leader", "a b"], "node3"),
                         (out["storage.base"], out["runner.check"], out["runner.node"]))
        self.assertEqual(DEFAULTS, cfg, "the loaded config itself unchanged")
        self.assertEqual(dict(DEFAULTS), {k: v for k, v in out.items() if k not in
                                          ("storage.base", "runner.check", "runner.node")} | {
            "storage.base": None, "runner.check": None, "runner.node": None})

    def test_a_site_of_its_own(self):
        m = self.fresh("storage: {dataset: tank/bake, pve_id: bake, disk: tank-zfs}\n"
                       "state: {dir: /etc/pve/priv/bake/lib}\n"
                       "naming:\n  image_prefix: os\n  note_prefix: bake\n  tags: {build: bake-build}\n"
                       "timezone: UTC\nrunner: {check: [/usr/local/sbin/leader], no_line: null}\n"
                       "notify: {backend: command, command: [/usr/local/bin/notify, --to, ops]}\n"
                       "hooks: {after_readback: [/usr/local/sbin/apply], prune_journals: [/usr/local/sbin/audit, -p],\n"
                       "        archive: [/usr/local/sbin/keep, '{path}'], restore: [/a/get, '{dest}', '{baseline}']}\n"
                       "hints: {refresh: 'bake refresh {name}'}\njobs: {max_minutes: 570}\n")
        self.assertEqual(570 * 60, m.JOB_MAX, "the site's maximum")
        self.assertEqual(690 * 60 + m.STOP_LIMIT, m.job_stale_after(),
                         "a run record is stale only after a build unit's start and stop limits")
        self.assertIn(f"TimeoutStopSec={m.STOP_LIMIT // 60}min\n",
                      m.render(None, "/x", None)["pvebakery-refresh.service"])
        for name, limit in (("pvebakery@.service", 690), ("pvebakery-refresh.service", 600)):
            self.assertIn(f"TimeoutStartSec={limit}min\n", m.render(None, "/x", None)[name],
                          "the units' start limit moves with it: 570 + 30 minutes for the lock, and a build's 30 "
                          "for the library and 60 to publish")
        self.assertEqual(("tank/bake", "tank", "/tank/bake", "bake", "tank-zfs", "bake-build"),
                         (m.DATASET, m.POOL, m.BASE, m.STORAGE, m.DISK_STORAGE, m.TAG))
        self.assertEqual("/etc/pve/priv/bake/lib/state.json", m.STATE)
        self.assertTrue(m.IMAGE_RE.fullmatch("os-hello-1.0.0-3.qcow2"))
        self.assertFalse(m.IMAGE_RE.fullmatch("img-hello-1.0.0-3.qcow2"))
        self.assertEqual("bake-image: os-hello-1.0.0-3", m.image_note("os-hello-1.0.0-3.qcow2"))
        self.assertEqual("os-hello-1.0.0-3", m.NOTE_IMAGE.search("x\nbake-image: os-hello-1.0.0-3").group(1))
        self.assertEqual("bake refresh web", m.hint("refresh", name="web"))
        self.assertEqual(("/usr/local/sbin/leader",), m.RUNNER_CHECK)
        self.assertIsNone(m.NOT_RUNNER)
        self.assertEqual(("command", ("/usr/local/bin/notify", "--to", "ops")), (m.NOTIFY, m.NOTIFY_COMMAND))
        self.assertEqual((("/usr/local/sbin/apply",), (), ("/usr/local/sbin/audit", "-p")),
                         (m.AFTER_READBACK, m.JOURNAL_EXPORT, m.JOURNAL_PRUNE))
        self.assertEqual((("/usr/local/sbin/keep", "{path}"), ("/a/get", "{dest}", "{baseline}")),
                         (m.ARCHIVE_HOOK, m.RESTORE_HOOK))

    def test_more_than_one_build_at_a_time(self):
        m = self.fresh("jobs: {max_builds: 3}\n")
        self.assertEqual(3, m.MAX_BUILDS)
        for name, limit in (("pvebakery@.service", 390), ("pvebakery-refresh.service", 270)):
            self.assertIn(f"TimeoutStartSec={limit}min\n", m.render(None, "/x", None)[name],
                          "30 more minutes for a build, which may wait for room beside another")
        self.assertEqual(390 * 60 + m.STOP_LIMIT, m.job_stale_after())

    def test_strict(self):
        self.fails("storage:\n  datset: x/y\n", "unknown key storage.datset (known: base, dataset, disk", 2)
        self.fails("naming:\n  tags:\n    guest: a\n    guest: b\n", "naming.tags.guest: set twice", 4)
        self.fails("a: &x 1\nstorage: *x\n", "aliases aren't allowed")
        self.fails("timezone: null\n---\ntimezone: null\n", "not YAML")
        self.fails("refresh: {replicate_schedule: */15}\n", "not YAML")
        self.fails("storage: rpool\n", "storage: expected a mapping", 1)
        self.fails("state:\n  dir: relative/path\n", "state.dir: an absolute path", 2)
        self.fails("tree: trees/mine\n", "tree: an absolute path")
        self.fails("warn: {source_down_days: 'two'}\n", "a whole number of days")
        self.fails("warn: {image_max_days: true}\n", "a whole number of days")
        for bad in ("59", "1441", "'240'", "true", "240.5"):
            with self.subTest(max_minutes=bad):
                self.fails(f"jobs: {{max_minutes: {bad}}}\n", "jobs.max_minutes: a whole number of minutes (60-1440)",
                           1)
        for good in (60, 1440):
            with self.subTest(max_minutes=good):
                cfg = pk.load_config(self.write(f"jobs: {{max_minutes: {good}}}\n"))
                self.assertEqual(good, cfg["jobs.max_minutes"])
        for bad in ("0", "9", "'2'", "true", "1.5", "null"):
            with self.subTest(max_builds=bad):
                self.fails(f"jobs: {{max_builds: {bad}}}\n", "jobs.max_builds: a whole number of builds (1-8)", 1)
        for good in (1, 8):
            with self.subTest(max_builds=good):
                cfg = pk.load_config(self.write(f"jobs: {{max_builds: {good}}}\n"))
                self.assertEqual(good, cfg["jobs.max_builds"])
        self.fails("naming: {image_prefix: Img}\n", "naming.image_prefix: 'Img' isn't a valid value")
        self.fails("naming: {tags: {guest: 'a;b'}}\n", "naming.tags.guest")
        self.fails("timezone: Mars/Olympus\n", "timezone: an IANA zone name")
        self.fails("runner: {node: 'node 1'}\n", "runner.node: a node name")
        self.fails("runner: {check: [leader]}\n", "the command's first word must be an absolute path")
        self.fails("runner: {check: /usr/bin/leader}\n", "a command as a list of strings")
        self.fails("runner: {check: [/usr/bin/leader], no_line: '(.*) no'}\n", "two groups")
        self.fails("runner: {node: node1, check: [/usr/bin/leader]}\n", "runner: node or check, not both")
        self.fails("runner: {no_line: '(\\S+) no, (\\S+) is'}\n", "runner.no_line goes with runner.check")
        self.fails("notify: {backend: email}\n", "notify.backend: one of none, slack, command")
        self.fails("notify: {backend: command}\n", "notify.backend command needs notify.command")
        self.fails("hooks: {export_journal: [/a, '{disk}']}\n", "unknown field(s) disk (known: vol, guest, image)")
        self.fails("hooks: {archive: [/a, '{dest}']}\n",
                   "unknown field(s) dest (known: image, path, kind, manifest, baseline)")
        self.fails("hooks: {restore: [/a, '{image}', '--to={dest}']}\n",
                   "hooks.restore: the command needs the field(s) {baseline}")
        self.fails("hooks: {restore: [/a, '{image}']}\n",
                   "hooks.restore: the command needs the field(s) {dest}, {baseline}")
        self.fails("hints: {refresh: 'refresh {guest}'}\n",
                   "hints.refresh: one line of text whose fields are only {name}")
        self.fails("hints: {redeploy: 'oops {'}\n", "hints.redeploy")
        self.fails("x" * (pk.CONFIG_MAX + 1), "over 64 KiB")
        with self.assertRaises(pk.ConfigError) as cm:
            pk.load_config(os.path.join(self.d, "missing.yaml"))
        self.assertIn("can't read it", str(cm.exception))
        self.assertEqual(DEFAULTS, pk.load_config(self.write("")), "an empty file: the defaults")
        self.assertEqual(DEFAULTS, pk.load_config(self.write("# nothing set\n")))
        self.assertEqual(dict(DEFAULTS, **{"runner.check": ["/usr/bin/leader"], "runner.no_line": r"(\S+) no (\S+)"}),
                         pk.load_config(self.write(
                             "runner: {check: [/usr/bin/leader], no_line: '(\\S+) no (\\S+)'}\n")))

    def test_a_path_that_is_only_slashes_or_dots_is_refused(self):
        """`//` read as the empty string, which a command then took as the current directory."""
        for bad in ("//", "///", "/.", "/./", "/x/..", "/..//"):
            with self.subTest(bad=bad):
                self.fails(f"state:\n  records: '{bad}'\n", "state.records: an absolute path", 2)
                self.fails(f"secrets:\n  sources:\n    t:\n      type: file\n      path: '{bad}'\n",
                           "path: an absolute path other than /", 5)
        for good, want in (("/srv/x/", "/srv/x"), ("/srv//x", "/srv//x"), ("/x", "/x")):   # as before
            with self.subTest(good=good):
                self.assertEqual(want, pk.load_config(self.write(f"state: {{records: {good}}}\n"))["state.records"])

    def test_a_value_yaml_cant_read_names_its_line(self):
        for text, line in (("tree: !!int x\n", 1), ("warn:\n  image_max_days: !!bool x\n", 2),
                           ("storage:\n  quota: !!timestamp x\n", 2), ("timezone: 2026-13-45\n", 1),
                           ("runner:\n  check:\n    - /x\n    - !!int y\n", 4),
                           ("sources:\n  a:\n    type: !!float x\n", 3)):
            with self.subTest(text=text):
                self.fails(text, "not YAML: a value it can't read", line)

    def test_deep_nesting_is_not_yaml_not_a_crash(self):
        self.fails("timezone: null\ntree: " + "[" * 2000 + "]" * 2000 + "\n", "not YAML: nested too deeply", 2)

    def test_a_secret_sources_env_sets_each_variable_once(self):
        self.fails("secrets:\n  sources:\n    op:\n      type: command\n      argv: [/x, '{ref}']\n"
                   "      env:\n        A: '1'\n        A: '2'\n", "secrets.sources.op.env.A: set twice", 8)

    def test_a_no_line_python_cant_compile_is_refused(self):
        for rx in ("(a{99999999999999999999})(b)", "(" * 3000):
            with self.subTest(rx=rx[:30]):
                self.fails(f"runner: {{check: [/x], no_line: '{rx}'}}\n", "runner.no_line: a regular expression", 1)

    def test_a_hint_is_only_plain_fields(self):
        """A conversion or a format passed the check, then failed (or not) when the hint was used, in a message."""
        for bad in ("{name!x}", "{name!r}", "{name:d}", "{name:>10}", "{name:{vmid}}", "{name.x}", "{name[0]}", "{}"):
            with self.subTest(bad=bad):
                self.fails(f"hints:\n  refresh: 'bake {bad}'\n",
                           "hints.refresh: one line of text whose fields are only {name}", 2)
        for good in ("bake {name} {name}", "bake {{x}} {name}", "bake"):
            with self.subTest(good=good):
                self.assertEqual(good, pk.load_config(self.write(f"hints: {{refresh: '{good}'}}\n"))["hints.refresh"])

    def test_a_bad_config_fails_the_import(self):
        # Imported (not run as a program), config raises. The load's modules are its own, so its ConfigError is its
        # own class too (bakery.load): pvebakery.config's ConfigError, not pk's
        with self.assertRaisesRegex(Exception, r"fresh\.yaml:1: warn\.image_max_days: a whole number") as cm:
            self.fresh("warn: {image_max_days: 0}\n")
        self.assertEqual(("pvebakery.config", "ConfigError"),
                         (type(cm.exception).__module__, type(cm.exception).__name__))

    def test_config_path(self):
        self.assertEqual("/c.yaml", pk.config_path(["pvebakery", "--config", "/c.yaml", "check"],
                                                   {"PVEBAKERY_CONFIG": "/e"}))
        self.assertEqual("/c.yaml", pk.config_path(["pvebakery", "--config=/c.yaml", "check"], {}))
        self.assertEqual("/e", pk.config_path(["pvebakery", "check", "--config", "/c.yaml"],
                                              {"PVEBAKERY_CONFIG": "/e"}), "only as the first argument")
        pve, old, none = (os.path.join(self.d, n) for n in ("pve.yaml", "old.yaml", "none.yaml"))
        self.write("", "pve.yaml")
        self.write("", "old.yaml")
        for default, older, want, why in ((pve, old, pve, "both: the cluster filesystem's"),
                                          (none, old, old, "only the old per-node path: still read"),
                                          (pve, none, pve, "only the cluster filesystem's"),
                                          (none, none, None, "no file: every default")):
            with mock.patch.object(pk, "CONFIG_DEFAULT", default), mock.patch.object(pk, "CONFIG_OLD", older):
                self.assertEqual(want, pk.config_path(["pvebakery", "check"], {}), why)
                self.assertEqual(want, pk.config_path([], {"PVEBAKERY_CONFIG": ""}), why)
                self.assertEqual("/e", pk.config_path([], {"PVEBAKERY_CONFIG": "/e"}), "the environment first")
        self.assertEqual(("/etc/pve/pvebakery/pvebakery.yaml", "/etc/pvebakery/pvebakery.yaml"),
                         (pk.CONFIG_DEFAULT, pk.CONFIG_OLD))

    def test_config_warnings_and_defaults(self):
        pve, old = self.write("", "pve.yaml"), self.write("", "old.yaml")
        with mock.patch.object(pk, "CONFIG_DEFAULT", pve), mock.patch.object(pk, "CONFIG_OLD", old):
            self.assertEqual([f"{old} is never read while {pve} is there: remove it, on every node"],
                             pk.config_warnings(pve), "both there")
            self.assertEqual([], pk.config_warnings(old), "the old one read: nothing beside it")
            self.assertEqual([], pk.config_warnings(None))
            self.assertEqual([], pk.config_warnings(os.path.join(self.d, "elsewhere.yaml")))
            self.assertTrue(pk.is_default(pve))
            self.assertFalse(pk.is_default(old), "not what the search finds while the other is there")
            self.assertFalse(pk.is_default(os.path.join(self.d, "elsewhere.yaml")) or pk.is_default(None))
            os.remove(old)
            self.assertEqual([], pk.config_warnings(pve), "only the cluster filesystem's")
            os.remove(pve)
            self.write("", "old.yaml")
            self.assertTrue(pk.is_default(old), "the old path alone: what the search finds")

    def test_cluster_filesystem_not_mounted(self):
        """/etc/pve as an empty directory (pve-cluster down): an error, never the old path's copy or the defaults,
        unless --config or $PVEBAKERY_CONFIG names the file."""
        old = self.write("", "old.yaml")
        unmounted = os.path.join(self.d, "pve")
        os.mkdir(unmounted)
        with mock.patch.object(pk, "CONFIG_MOUNT", unmounted), mock.patch.object(pk, "CONFIG_OLD", old), \
                mock.patch.object(pk, "CONFIG_DEFAULT", os.path.join(unmounted, "pvebakery", "pvebakery.yaml")):
            with self.assertRaisesRegex(pk.ConfigError, f"{unmounted} isn't mounted or can't be read"):
                pk.config_path(["pvebakery", "daily"], {})
            self.assertEqual("/e", pk.config_path([], {"PVEBAKERY_CONFIG": "/e"}))
            self.assertEqual("/c", pk.config_path(["pvebakery", "--config", "/c", "daily"], {}))
            self.assertFalse(pk.is_default(old), "named in the units, then")
        with mock.patch.object(pk, "CONFIG_MOUNT", "/"), mock.patch.object(pk, "CONFIG_OLD", old):
            self.assertEqual(old, pk.config_path([], {}), "a mounted filesystem: the search goes on")
        with mock.patch.object(pk, "CONFIG_MOUNT", os.path.join(self.d, "none")), \
                mock.patch.object(pk, "CONFIG_OLD", old):
            self.assertEqual(old, pk.config_path([], {}), "no /etc/pve at all (not a node): the search goes on")
        real_stat = os.stat

        def dead(path, *a, **kw):   # a crashed pmxcfs: its mount point answers ENOTCONN
            if path == "/dead-pve":
                raise OSError(107, "Transport endpoint is not connected")
            return real_stat(path, *a, **kw)
        with mock.patch.object(pk, "CONFIG_MOUNT", "/dead-pve"), mock.patch.object(pk, "CONFIG_OLD", old), \
                mock.patch("os.stat", dead):
            with self.assertRaisesRegex(pk.ConfigError, "/dead-pve isn't mounted or can't be read"):
                pk.config_path([], {})

    def test_cli_config_option(self):
        with open(bakery.SITE_CONFIG, encoding="utf-8") as f:   # the fixture tree's sources
            good = self.write(f.read() + "warn: {image_max_days: 40}\n", "good.yaml")
        bad = self.write("warn: {image_max_days: 0}\n", "bad.yaml")
        env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}

        def cli(*argv):
            return subprocess.run([sys.executable, "-I", bakery.BIN, *argv], capture_output=True, text=True, env=env,
                                  timeout=120)
        p = cli("--config", good, "--root", bakery.TREE, "check")
        self.assertEqual(0, p.returncode, p.stderr)
        p = cli(f"--config={bad}", "--root", bakery.TREE, "check")
        self.assertEqual(2, p.returncode)
        self.assertIn(f"pvebakery: {bad}:1: warn.image_max_days: a whole number of days", p.stderr)
        p = cli("--root", bakery.TREE, "--config", good, "check")
        self.assertEqual(2, p.returncode)
        self.assertIn("--config must be the first argument", p.stderr)
        p = cli("--config", good, "--version")
        with open(os.path.join(bakery.REPO, "VERSION"), encoding="utf-8") as f:
            self.assertEqual((0, f"pvebakery {f.read().strip()}\n"), (p.returncode, p.stdout), p.stderr)
        p = cli("--config", good, "--help")
        self.assertIn("pvebakery refresh [GUEST ...]", p.stdout, "--help lists every command")
        env["PVEBAKERY_CONFIG"] = bad   # $PVEBAKERY_CONFIG is read the same way
        p = cli("--root", bakery.TREE, "check")
        self.assertEqual(2, p.returncode)
        self.assertIn(f"pvebakery: {bad}:1: warn.image_max_days", p.stderr)

    def test_notify_backends(self):
        out = os.path.join(self.d, "posted")
        cmd = self.script("notify", f"cat > {shlex.quote(out)}\n")
        with mock.patch.object(pk, "NOTIFY", "command"), mock.patch.object(pk, "NOTIFY_COMMAND", (cmd,)):
            self.assertTrue(pk.slack(":x: <b> @here broke", alert=True))
        with open(out, encoding="utf-8") as f:
            self.assertEqual({"level": "alert", "text": ":x: b here broke"}, json.load(f))
        with mock.patch.object(pk, "NOTIFY", "command"), mock.patch.object(pk, "NOTIFY_COMMAND", (cmd,)):
            self.assertTrue(pk.slack("fine", alert=False))
        with open(out, encoding="utf-8") as f:
            self.assertEqual({"level": "info", "text": "fine"}, json.load(f))
        with mock.patch.object(pk, "NOTIFY", "none"), mock.patch("urllib.request.urlopen") as u:
            self.assertFalse(pk.slack("x", alert=False))
        u.assert_not_called()
        with mock.patch.object(pk, "NOTIFY", "command"), mock.patch.object(pk, "NOTIFY_COMMAND", ("/bin/false",)), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertFalse(pk.slack("x", alert=False), "never raises")

    def test_slack_files_from_the_config(self):
        hook = "https://" + "hooks.slack.com" + "/services/T0/B0/" + "x" * 8   # a placeholder, not a webhook
        with open(os.path.join(self.d, "routine"), "w", encoding="utf-8") as f:
            f.write(hook + "1\n")
        with open(os.path.join(self.d, "alerts"), "w", encoding="utf-8") as f:
            f.write(hook + "2\n")
        sent = []
        resp = mock.Mock()
        resp.read.return_value = b"ok"
        with mock.patch.object(pk, "NOTIFY", "slack"), mock.patch.object(pk, "WEBHOOKS", self.d), \
                mock.patch.object(pk, "WEBHOOK_FILE", "routine"), \
                mock.patch("urllib.request.urlopen", lambda req, timeout: sent.append(req.full_url) or resp):
            with mock.patch.object(pk, "ALERTS_WEBHOOK_FILE", None):
                self.assertTrue(pk.slack("x", alert=True), "no alerts file: the routine one")
            with mock.patch.object(pk, "ALERTS_WEBHOOK_FILE", "alerts"):
                self.assertTrue(pk.slack("x", alert=True))
                self.assertTrue(pk.slack("x", alert=False))
        self.assertEqual([hook + "1", hook + "2", hook + "1"], sent)

    def test_hooks_off(self):
        g = types.SimpleNamespace(node="node1", lt={"name": "web"}, name="web")
        log = mock.Mock()
        with mock.patch.object(pk, "JOURNAL_EXPORT", ()), mock.patch.object(pk, "node_run") as nr:
            self.assertTrue(pk.export_journal(g, "local-zfs:vm-1-disk-0", None, "its destroy", log))
        nr.assert_not_called()
        with mock.patch.object(pk, "JOURNAL_PRUNE", ()), mock.patch.object(pk, "node_run") as nr:
            pk.prune_journals("node1", log)
        nr.assert_not_called()
        log = types.SimpleNamespace(read_back=["web"], line=mock.Mock())
        with mock.patch.object(pk, "AFTER_READBACK", ()), mock.patch.object(pk, "run") as run:
            self.assertEqual(0, pk.apply_now(["web"], log))
            self.assertTrue(pk.reapply(log))
        run.assert_not_called()

    def test_hooks_from_the_config(self):
        g = types.SimpleNamespace(node="node1", lt={"name": "web"}, name="web")
        log = mock.Mock()
        done = subprocess.CompletedProcess([], 0, "exported", "")
        with mock.patch.object(pk, "JOURNAL_EXPORT", ("/x/export", "--vol={vol}", "{guest}", "{image}", "{x}")), \
                mock.patch.object(pk, "node_run", return_value=done) as nr:
            self.assertTrue(pk.export_journal(g, "z:vm-1-disk-0", "img-web-1.0.0-2.qcow2", "its destroy", log))
        self.assertEqual(["/x/export", "--vol=z:vm-1-disk-0", "web", "img-web-1.0.0-2", "{x}"], nr.call_args[0][1])
        with mock.patch.object(pk, "JOURNAL_PRUNE", ("/x/audit", "--prune")), \
                mock.patch.object(pk, "node_run", return_value=done) as nr:
            pk.prune_journals("node2", log)
        self.assertEqual(("node2", ["/x/audit", "--prune"]), nr.call_args[0][:2])
        log = types.SimpleNamespace(read_back=["web"], line=mock.Mock())
        for conf in ("/etc/x/site.yaml", None):
            with mock.patch.object(pk, "AFTER_READBACK", ("/x/apply it", "--now")), \
                    mock.patch.object(pk, "CONFIG_FILE", conf), mock.patch.object(pk, "run") as run:
                pk.reapply(log)
            argv = run.call_args[0][0]
            self.assertIn("--expand-environment=no", argv, "a ${...} in the hook or a hint is kept as it is")
            shell = argv[-1]
            self.assertIn("do '/x/apply it' --now; rc=$?;", shell)
            # Still busy after the last try: an alert through `pvebakery notify`, then exit 75 as before
            gave_up = shell.split("75) ", 1)[1].split("; exit 75 ;;")[0]
            argv = shlex.split(gave_up)
            self.assertEqual(["/usr/bin/python3", "-I", pk.module("units").entry()], argv[:3])
            self.assertEqual(["--config", conf] if conf else [], argv[3:-3], "the site config this run read")
            self.assertEqual(["notify", "--alert"], argv[-3:-1])
            self.assertRegex(argv[-1], r"^:x: web changed but the re-apply gave up: .*busy \(exit 75\)")

    def test_reapply_alerts_on_any_failure(self):
        """The unit's script, run by sh with a hook that exits <rc> and an echo for `pvebakery notify`: 0 and 76 post
        nothing, 75 (every try) the give-up, any other exit its own alert naming the status; the unit exits <rc>."""
        log = types.SimpleNamespace(read_back=["web"], line=mock.Mock())
        for rc, said in ((0, None), (76, None), (75, "gave up"), (1, "failed: the after-readback hook exited 1:"),
                         (139, "failed: the after-readback hook exited 139:")):
            with mock.patch.object(pk, "AFTER_READBACK", ("/bin/sh", "-c", f"exit {rc}")), \
                    mock.patch.object(pk, "hint", lambda which, **f: "it's ${HOME} $rc"), \
                    mock.patch.object(pk, "notify_argv", lambda text: ["echo", text]), \
                    mock.patch.object(pk, "run") as run:
                pk.reapply(log)
            shell = run.call_args[0][0][-1].replace("$(seq 60)", "1").replace("sleep 30", ":")
            p = subprocess.run(["/bin/sh", "-c", shell], capture_output=True, text=True, check=False)
            self.assertEqual(rc, p.returncode, shell)
            if said is None:
                self.assertEqual("", p.stdout, rc)
            else:
                self.assertIn(said, p.stdout, rc)
                self.assertIn("it's ${HOME} $rc", p.stdout, "the site's hint isn't expanded")

    def test_notify(self):
        with mock.patch.object(pk, "slack", return_value=True) as sl:
            self.assertEqual(0, pk.main(["notify", "--alert", "gave up"]))
            sl.assert_called_once_with("gave up", alert=True)
            sl.reset_mock()
            self.assertEqual(0, pk.main(["notify", "fine"]))
            sl.assert_called_once_with("fine", alert=False)
            sl.return_value = False
            self.assertEqual(1, pk.main(["notify", "not sent"]), "exit 1 when it didn't go")

    def test_timezone(self):   # needs the system's tzdata (CI installs it; tests/run.sh says so)
        now = datetime.datetime(2026, 10, 16, 17, 30, tzinfo=datetime.timezone.utc)   # 03:30 here (+10:00)
        self.assertTrue(pk.in_window("03:00-04:00", now), "the node's zone by default")
        m = self.fresh("timezone: UTC\n")
        self.assertFalse(m.in_window("03:00-04:00", now))
        self.assertTrue(m.in_window("17:00-18:00", now))
        self.assertEqual("Europe/Berlin", pk.load_config(self.write("timezone: Europe/Berlin\n"))["timezone"])

    def test_the_timers_run_in_the_timezone_the_windows_are_read_in(self):
        u = self.fresh("timezone: Europe/Berlin\n").render("kt", "/x")
        self.assertIn("OnCalendar=*-*-* 02:15 Europe/Berlin\nOnCalendar=*-*-* 03:00 Europe/Berlin\n",
                      u["kt-daily.timer"])
        self.assertIn("OnCalendar=Mon *-*-* 09:00 Europe/Berlin\n", u["kt-summary.timer"])


class Sources(ConfigBase):
    """pvebakery.yaml's `sources`: none by default; each checked by its type, naming the file and line."""
    GH = ("sources:\n  tool:\n    type: github-release\n    repo: example-org/tool\n"
          "    asset: tool-{version}.tar.gz\n")
    APT = "sources:\n  pkg:\n    type: apt\n    index: https://apt.example.org/Packages\n    package: example-tool\n"

    def test_none_by_default(self):
        self.assertEqual({}, pk.load_config(None)["sources"])
        self.assertEqual({}, pk.load_config(self.write("sources: {}\n"))["sources"])
        self.assertEqual({}, pk.load_config(self.write("sources:\n"))["sources"])

    def test_each_type_and_its_fields(self):
        cfg = pk.load_config(self.write(self.GH + self.APT[len("sources:\n"):]))
        self.assertEqual(cfg["sources"], {
            "tool": {"type": "github-release", "repo": "example-org/tool", "asset": "tool-{version}.tar.gz",
                     "notes_sha": None},
            "pkg": {"type": "apt", "index": "https://apt.example.org/Packages", "package": "example-tool"}})
        m = self.fresh(self.GH + self.APT[len("sources:\n"):])
        self.assertEqual(m.RESOLVABLE, {"tool": ("version", "sha256"), "pkg": ("version",)})
        self.assertEqual(self.fresh("").RESOLVABLE, {}, "no sources: nothing a recipe can resolve")

    def test_bad_sources_fail_naming_the_line(self):
        for text, msg, line in (
                ("sources: [a]\n", "sources: expected a mapping", 1),
                ("sources:\n  Tool:\n    type: apt\n", "sources.Tool: a source's name", 2),
                ("sources:\n  debian-13-standard:\n    type: apt\n", "is a parent image, built in", 2),
                ("sources:\n  debian-security:\n    type: apt\n", "is a built-in security index's name", 2),
                ("sources:\n  debian-backports:\n    type: apt\n",
                 "sources.debian-backports: names starting with debian-, ubuntu-, almalinux-, rocky- or alpine- "
                 "are kept",
                 2),
                ("sources:\n  ubuntu-security:\n    type: apt\n", "is a built-in security index's name", 2),
                ("sources:\n  ubuntu-24-04:\n    type: apt\n",
                 "sources.ubuntu-24-04: names starting with debian-, ubuntu-, almalinux-, rocky- or alpine- are kept",
                 2),
                ("sources:\n  almalinux-security:\n    type: apt\n", "is a built-in security index's name", 2),
                ("sources:\n  almalinux-10-standard:\n    type: apt\n", "is a parent image, built in", 2),
                ("sources:\n  almalinux-epel:\n    type: apt\n",
                 "sources.almalinux-epel: names starting with debian-, ubuntu-, almalinux-, rocky- or alpine- are kept",
                 2),
                # Alpine's built-in names hold dots, which a site's source name can't: refused for that first
                ("sources:\n  alpine-3.24-security:\n    type: apt\n",
                 "sources.alpine-3.24-security: a source's name is lower-case letters, digits and -", 2),
                ("sources:\n  alpine-3.25-cloudinit:\n    type: apt\n",
                 "sources.alpine-3.25-cloudinit: a source's name is lower-case letters, digits and -", 2),
                ("sources:\n  alpine-edge:\n    type: apt\n",
                 "sources.alpine-edge: names starting with debian-, ubuntu-, almalinux-, rocky- or alpine- are kept",
                 2),
                ("sources:\n  tool-security:\n    type: apt\n",
                 "sources.tool-security: names ending in -security are kept", 2),
                (self.APT + "  fedora-security:\n    type: apt\n",
                 "sources.fedora-security: names ending in -security", 6),
                ("sources:\n  tool: github-release\n", "sources.tool: expected a mapping", 2),
                ("sources:\n  tool:\n    repo: a/b\n", "sources.tool: missing type", 3),
                ("sources:\n  tool:\n    type: pypi\n", "sources.tool.type: one of apt, github-release", 3),
                ("sources:\n  tool:\n    type: apt\n    index: https://x.example/P\n",
                 "sources.tool: missing package (type apt)", 3),
                ("sources:\n  tool:\n    type: [apt]\n", "sources.tool.type: one of apt, github-release", 3),
                ("sources:\n  tool:\n    type: {apt: 1}\n", "sources.tool.type: one of apt, github-release", 3),
                (self.GH + "    extra: 1\n", "unknown key sources.tool.extra", 6),
                (self.GH.replace("example-org/tool", "example-org"), "sources.tool.repo: a GitHub owner/name", 4),
                (self.GH.replace("example-org/tool", "example-org/.."), "sources.tool.repo: a GitHub owner/name", 4),
                (self.GH.replace("example-org/tool", "example-org/.x"), "sources.tool.repo: a GitHub owner/name", 4),
                (self.GH.replace("tool-{version}", "tool-{tag}"), "sources.tool.asset: a file name", 5),
                (self.GH.replace("tool-{version}", "../tool"), "sources.tool.asset: a file name", 5),
                (self.GH + "    notes_sha: a b\n", "sources.tool.notes_sha: a marker", 6),
                (self.APT.replace("https://", "http://"), "sources.pkg.index: an https URL", 4),
                (self.APT.replace("https://apt.example.org/Packages", "https://x.example/P;$(id)"),
                 "sources.pkg.index: an https URL", 4),
                (self.APT.replace("example-tool", "Example"), "sources.pkg.package: a Debian package name", 5),
                (self.APT + "  pkg:\n    type: apt\n", "sources.pkg: set twice", 6),
                (self.APT + "    package: other\n", "sources.pkg.package: set twice", 6)):
            with self.subTest(msg=msg):
                self.fails(text, msg, line)

    def test_reserved_prefixes_are_every_parents_distribution_and_documented(self):
        """The reserved source prefixes come from parentdefs.BUILTIN (one per parent's distribution), so a new parent
        reserves its own; docs/config.md's sources section lists exactly them
        (https://github.com/sethkor/pvebakery/issues/114)."""
        want = tuple(dict.fromkeys(f"{p.distro}-" for p in pk.module("parentdefs").BUILTIN.values()))
        self.assertEqual(pk.RESERVED_SOURCE_PREFIXES, want, "each parent's distribution once, in BUILTIN's order")
        self.assertEqual(want, ("debian-", "ubuntu-", "almalinux-", "rocky-", "alpine-"), "today's parents")
        self.assertTrue(all(n.startswith(pk.RESERVED_SOURCE_PREFIXES) for n in pk.PARENTS), "every parent's name")
        with open(os.path.join(bakery.REPO, "docs", "config.md"), encoding="utf-8") as f:
            line = re.search(r"not starting with a built-in distro prefix \(([^)]*)\)", f.read())
        self.assertIsNotNone(line, "docs/config.md's sources section names the reserved prefixes")
        self.assertEqual(re.findall(r"`([^`]+)`", line.group(1)), list(pk.RESERVED_SOURCE_PREFIXES))


class Names(ConfigBase):
    """naming.* and guest.*: the fixed names a site can keep its own of (test_names.py: each reaches every use), each
    one shell-safe and the shape its use needs."""

    def test_bad_names_fail_naming_the_line(self):
        for text, msg in (
                ("naming: {temp_suffix: pvebakery-new}", "naming.temp_suffix"),   # a suffix starts with .
                ("naming: {temp_suffix: '.new; rm -rf /'}", "naming.temp_suffix"),
                ("naming: {temp_suffix: .a/b}", "naming.temp_suffix"),
                ("naming: {host_key_dropin: host-key}", "naming.host_key_dropin"),   # sshd reads *.conf only
                ("naming: {host_key_dropin: ../x.conf}", "naming.host_key_dropin"),
                ("naming: {host_key_dropin: 50-cloud-init.conf}", "naming.host_key_dropin"),   # a package's own
                ("naming: {host_key_dropin: kt-hostkey.conf}", "naming.host_key_dropin"),
                ("naming: {host_key_dropin: -host-key.conf}", "naming.host_key_dropin"),
                ("naming: {host_key_dropin: 'a b-host-key.conf'}", "naming.host_key_dropin"),
                ("guest: {secrets_dir: /etc/x/s}", "unknown key guest.secrets_dir"),   # always <config_dir>/secrets
                ("naming: {seal_dropin: 'a b.conf'}", "naming.seal_dropin"),
                ("naming: {seal_dropin: kt-seal.conf}", "naming.seal_dropin"),   # must sort last: zz-
                ("naming: {seal_dropin: zz-.conf}", "naming.seal_dropin"),
                ("naming: {data_label: a-label-of-17-chr}", "naming.data_label"),   # ext4: 16 at most
                ("naming: {data_label: \"x'y\"}", "naming.data_label"),
                ("naming: {created_marker: ..}", "naming.created_marker"),
                ("naming: {created_marker: a/b}", "naming.created_marker"),
                ("naming: {baseline_header: 'two words'}", "naming.baseline_header"),
                ("naming: {unit_prefix: x@y}", "naming.unit_prefix"),
                ("naming: {unit_prefix: Caps}", "naming.unit_prefix"),
                ("naming: {instance_prefix: under_score}", "naming.instance_prefix"),   # a VM name is a DNS name
                ("naming: {log_prefix: 'a: b'}", "naming.log_prefix"),
                ("naming: {component_dir: /opt/pvebakery}", "naming.component_dir"),   # stays in the image
                ("naming: {component_dir: /tmp}", "naming.component_dir"),
                ("naming: {component_dir: \"/tmp/a'b\"}", "naming.component_dir"),
                ("naming: {log_prefix: ''}", "naming.log_prefix"),
                ("guest: {config_dir: /etc}", "guest.config_dir: an absolute path at least two levels deep"),
                ("guest: {config_dir: etc/x}", "guest.config_dir"),
                ("guest: {config_dir: /etc/../root}", "guest.config_dir"),
                ("guest: {config_dir: /etc/sudoers.d}", "guest.config_dir: /etc/sudoers.d is, or is under, "
                                                        "/etc/sudoers.d, which the integrity baseline must never skip"),
                ("guest: {config_dir: /etc/ssh/sshd_config.d}", "is, or is under, /etc/ssh,"),
                ("guest: {config_dir: /etc/systemd/system}", "is, or is under, /etc/systemd,"),
                ("guest: {config_dir: /etc/cron.daily}", "is, or is under, /etc/cron.*,"),
                ("guest: {config_dir: /etc/rc2.d}", "is, or is under, /etc/rc*.d,"),
                ("guest: {config_dir: /opt/x}", "guest.config_dir: an absolute path at least two levels deep under"),
                ("guest: {config_dir: /etc/logrotate.d}", "is, or is under, /etc/logrotate.d,"),
                ("guest: {config_dir: /etc/lib}", "guest.config_dir: /etc/lib is named like a directory of code"),
                ("guest: {config_dir: /etc/SBin}", "guest.config_dir: /etc/SBin is named like a directory of code"),
                ("guest: {test_secrets_dir: /run/user/0/s}", "guest.test_secrets_dir: /run/user/0/s is under "
                                                             "/run/user, which users in the guest can write to"),
                ("guest: {test_secrets_dir: /run/lock}", "is under /run/lock,"),
                ("guest: {test_secrets_dir: /run/screen/s}", "is under /run/screen,"),
                ("guest: {test_secrets_dir: /run/shm/s}", "is under /run/shm,"),
                ("guest: {config_dir: /etc/apt}", "is, or is under, /etc/apt,"),
                ("guest: {config_dir: /etc/ssl}", "is, or is under, /etc/ssl,"),
                ("guest: {config_dir: /etc/x/y}", "guest.config_dir: a directory directly in /etc"),
                ("guest: {config_dir: /etc/initramfs}", "is, or is under, /etc/initramfs,"),
                ("guest: {test_secrets_dir: /etc/x/secrets}", "guest.test_secrets_dir: an absolute path at least "
                                                              "two levels deep under /run/")):
            with self.subTest(text=text):
                self.fails(text + "\n", msg, 1)

    def test_secrets_dir_is_always_config_dirs_secrets(self):
        self.assertEqual(pk.load_config(None)["guest.secrets_dir"], "/etc/pvebakery/secrets")
        self.assertEqual(pk.load_config(self.write("guest: {config_dir: /etc/site}\n"))["guest.secrets_dir"],
                         "/etc/site/secrets")

    def test_good_names(self):
        cfg = pk.load_config(self.write("naming: {temp_suffix: .x_y-1, host_key_dropin: 10-kt-host-key.conf, data_label: "
                                        "abcdefghijklmnop, created_marker: made, log_prefix: My.Tool_2, "
                                        "seal_dropin: zz-kt.conf}\n"
                                        "guest: {config_dir: /etc/x, "
                                        "test_secrets_dir: /run/x}\n"))
        self.assertEqual((cfg["naming.temp_suffix"], cfg["naming.data_label"], cfg["naming.created_marker"],
                          cfg["naming.log_prefix"], cfg["guest.config_dir"], cfg["guest.test_secrets_dir"],
                          cfg["guest.secrets_dir"], cfg["naming.seal_dropin"]),
                         (".x_y-1", "abcdefghijklmnop", "made", "My.Tool_2", "/etc/x", "/run/x",
                          "/etc/x/secrets", "zz-kt.conf"))


class Runner(ConfigBase):
    """jobs.is_runner: runner.node (this node's name, $PVEBAKERY_NODE here: node1) or runner.check (exit 0 this node, 1
    not, anything else can't tell), never both; neither: no node is the runner. Fails closed."""

    NO_LINE = r"leader: (\S+) isn't the runner \((\S+) is\)"

    def setUp(self):
        super().setUp()
        bakery.patch(self, "RUNNER_NODE", None)
        bakery.patch(self, "RUNNER_CHECK", ())
        bakery.patch(self, "NOT_RUNNER", None)

    def check(self, text, rc, no_line=None):
        """runner.check: a script that prints <text> on stderr and exits <rc>."""
        path = self.script("leader", f"printf '%s\\n' {shlex.quote(text)} >&2\nexit {rc}\n" if text else
                           f"exit {rc}\n")
        pk.RUNNER_CHECK = (path, "check")   # undone by the patch's stop
        pk.NOT_RUNNER = re.compile(no_line) if no_line else None
        return path

    def test_the_node_named(self):
        self.assertEqual("node1", pk.here())
        pk.RUNNER_NODE = bakery.LOCAL
        self.assertIsNone(pk.is_runner())
        pk.RUNNER_NODE = bakery.OTHER
        self.assertEqual("node2 is the runner (runner.node)", pk.is_runner())

    def test_neither_is_no_runner(self):
        self.assertEqual(pk.NO_RUNNER, pk.is_runner())
        self.assertTrue(pk.NO_RUNNER.startswith("no runner configured"))
        self.assertEqual(pk.NO_RUNNER, pk.is_runner(), "the default config: no node runs the jobs")
        m = pk.config_env(pk.load_config(None), {})
        self.assertEqual((None, None), (m["runner.node"], m["runner.check"]))

    def test_the_check_says_yes_or_no(self):
        self.check("", 0)
        self.assertIsNone(pk.is_runner())
        self.check("node2 leads", 1)
        self.assertEqual("node2 leads", pk.is_runner(), "without no_line: any exit 1 is a plain no, its line")
        path = self.check("", 1)
        self.assertEqual(f"{path}: not the runner", pk.is_runner())

    def test_another_exit_is_cant_tell(self):
        for rc in (2, 3, 75, 127):
            self.check("broken", rc)
            self.assertEqual(f"can't tell if this node is the runner (check exit {rc})", pk.is_runner(), rc)

    def test_no_line_makes_a_plain_no(self):
        self.check("leader: node1 isn't the runner (node2 is)", 1, self.NO_LINE)
        self.assertEqual("leader: node1 isn't the runner (node2 is)", pk.is_runner(), "the check ran and said no")

    def test_no_line_naming_this_node_as_the_holder_is_cant_tell(self):
        # The runner itself may be failing: its own check saying it holds the role but exiting 1
        self.check("leader: node1 isn't the runner (node1 is)", 1, self.NO_LINE)
        why = pk.is_runner()
        self.assertTrue(why.startswith("can't tell if this node is the runner ("), why)
        self.assertIn("(node1 is)", why)

    def test_other_text_with_no_line_is_cant_tell(self):
        for text in ("Traceback (most recent call last):\n  File x\nKeyError: 'lease'", "", "something else",
                     "leader: node1 isn't the runner (node2 is)\nand more"):
            self.check(text, 1, self.NO_LINE)
            why = pk.is_runner()
            self.assertTrue(why.startswith("can't tell"), (text, why))
        self.check("", 1, self.NO_LINE)
        self.assertEqual("can't tell if this node is the runner (check exit 1, no message)", pk.is_runner())

    def test_a_timeout_or_a_check_that_wont_start_is_cant_tell(self):
        self.check("", 0)
        jobs = pk.module("jobs")
        with mock.patch.object(jobs.subprocess, "run", side_effect=subprocess.TimeoutExpired(["leader"], 30)):
            why = pk.is_runner()
        self.assertTrue(why.startswith("can't tell if this node is the runner (TimeoutExpired: "), why)
        path = self.write("#!/bin/sh\nexit 0\n", "not-executable")
        pk.RUNNER_CHECK = (path,)
        why = pk.is_runner()
        self.assertTrue(why.startswith("can't tell if this node is the runner (PermissionError: "), why)

    def test_a_missing_check_cant_tell(self):
        """A typo in runner.check's path on every node mustn't leave the cluster without a runner and nobody told."""
        pk.RUNNER_CHECK = (os.path.join(self.d, "missing"), "check")
        self.assertEqual(f"can't tell if this node is the runner (no {self.d}/missing here)", pk.is_runner())

    def test_cant_tell_alerts_from_the_timers_a_plain_no_is_quiet(self):
        posts = []
        bakery.patch(self, "slack", lambda text, alert: posts.append((alert, text)) or True)
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.check("broken", 2)
            self.assertTrue(pk.not_runner("daily"))
            self.assertTrue(posts and posts[-1][0] and "daily run on node1 didn't run" in posts[-1][1], posts)
            posts.clear()
            pk.RUNNER_CHECK = ()
            self.assertTrue(pk.not_runner("summary"))
            self.assertTrue(posts and "no runner configured" in posts[-1][1], posts)
            posts.clear()
            self.check("node2 leads", 1)
            self.assertTrue(pk.not_runner("daily"))
            self.assertTrue(pk.not_runner("refresh"))
            self.check("broken", 2)
            self.assertTrue(pk.not_runner("refresh"), "only the timers alert")
            self.assertEqual([], posts)
            self.check("", 0)
            self.assertFalse(pk.not_runner("daily"))
