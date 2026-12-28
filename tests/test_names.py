"""The fixed names pvebakery writes, from pvebakery.yaml's naming.* and guest.*: a site's own values (neutral ones here)
make every constant at import, and reach every place each is used: a VM build (instance names, test secrets, the
baseline's header), a container build (its seal's journald drop-in), the daily run's units, a refresh (temp files,
secrets, the data volume's label and created marker, HA and replication comments, the host-key drop-in, the
after-readback units) and pvebakery's own lines. And no module but config spells a default name itself."""
import glob
import gzip
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from _build import SECRET, SECRET_TEXT, Helpers
from _lxc import Lxc
from bakery import NOW, pk

# A site's names, neutral: none of them is pvebakery's default or any site's.
NAMES = """naming:
  temp_suffix: .kt-tmp
  host_key_dropin: kt-host-key.conf
  seal_dropin: zz-kt-seal.conf
  data_label: kt-data
  created_marker: .kt-made
  baseline_header: kt-baseline
  unit_prefix: kt-units
  instance_prefix: ktb
  log_prefix: kt-log
guest:
  config_dir: /etc/kt
  test_secrets_dir: /run/kt/secrets
"""
# Each constant the names make, the ones the code reads at each call: a fresh load with NAMES makes them, and the
# flow tests below patch pk with that load's values.
CONSTANTS = ("TEMP_SUFFIX", "HOST_KEY_DROPIN", "SEAL_DROPIN", "DATA_LABEL", "CREATED_MARKER", "BASELINE_HEADER",
             "UNIT_PREFIX", "INSTANCE_PREFIX", "LOG_PREFIX", "GUEST_CONFIG_DIR", "GUEST_SECRETS", "TEST_SECRETS",
             "HOST_KEY_CONF", "BASELINE_SKIP", "BASELINE_SKIP_LXC")
# Defaults that must not appear anywhere once a site has its own names, and that no module but config may spell
DEFAULTS = (".pvebakery-new", "pvebakery-host-key.conf", "zz-pvebakery-seal.conf", "pvebakery-data",
            ".pvebakery-created", "pvebakery baseline", "pvebakery@", "pvebakery-refresh", "pvebakery-handover",
            "pvebakery-reapply", "bake-hello", "/etc/pvebakery/secrets", "/run/pvebakery", "pvebakery refresh)",
            "pvebakery: ")
# In the code: a string starting "pvebakery: " (a docstring may say pvebakery: what a module is)
CODE_DEFAULTS = DEFAULTS[:-1] + ('f"pvebakery: ', '("pvebakery: ')


def site_config(d):
    """NAMES, plus the fixture tree's sources, as a file in <d>."""
    path = os.path.join(d, "names.yaml")
    with open(bakery.SITE_CONFIG, encoding="utf-8") as src, open(path, "w", encoding="utf-8") as f:
        f.write(src.read() + NAMES)
    return path


_LOADED = []


def names_load():
    """pvebakery loaded afresh with NAMES as its config (once per process)."""
    if not _LOADED:
        environ = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
        with tempfile.TemporaryDirectory() as d:
            environ["PVEBAKERY_CONFIG"] = site_config(d)
            with mock.patch.dict(os.environ, environ, clear=True):
                _LOADED.append(bakery.load("pk_names"))
    return _LOADED[0]


def use_names(test):
    """<test>'s pk with every name constant as NAMES makes it, and the stub agreeing on the temp suffix."""
    m = names_load()
    for k in CONSTANTS:
        test.patch(k, getattr(m, k))
    test.node(new_suffix=m.TEMP_SUFFIX)


class Log:
    def __init__(self):
        self.lines = []

    def line(self, s):
        self.lines.append(s)


class FromConfig(unittest.TestCase):
    def test_the_config_makes_every_constant(self):
        m = names_load()
        self.assertEqual(
            {k: getattr(m, k) for k in CONSTANTS[:12]},
            {"TEMP_SUFFIX": ".kt-tmp", "HOST_KEY_DROPIN": "kt-host-key.conf", "SEAL_DROPIN": "zz-kt-seal.conf",
             "DATA_LABEL": "kt-data", "CREATED_MARKER": ".kt-made", "BASELINE_HEADER": "kt-baseline",
             "UNIT_PREFIX": "kt-units", "INSTANCE_PREFIX": "ktb", "LOG_PREFIX": "kt-log", "GUEST_CONFIG_DIR": "/etc/kt",
             "GUEST_SECRETS": "/etc/kt/secrets", "TEST_SECRETS": "/run/kt/secrets"})
        self.assertEqual(m.HOST_KEY_CONF[1], "kt-host-key.conf")
        self.assertIn("/etc/kt/*", m.BASELINE_SKIP, "what a launch writes there isn't drift")
        self.assertNotIn("/etc/kt", m.BASELINE_SKIP, "the directory itself is audited: every build makes it")
        self.assertFalse(m.match_skip("/etc/ktx", m.BASELINE_SKIP), "the directory itself, not its siblings")
        self.assertIn("/etc/kt/secrets/*", m.BASELINE_SKIP)
        self.assertIn("/etc/ssh/sshd_config.d/kt-host-key.conf", m.BASELINE_SKIP_LXC)
        skips = " ".join(m.BASELINE_SKIP + m.BASELINE_SKIP_LXC)
        self.assertNotIn("pvebakery", skips, "the defaults' paths are audited again")

    def test_the_defaults_are_unchanged(self):
        self.assertEqual({k: getattr(pk, k) for k in CONSTANTS[:12]},
                         {"TEMP_SUFFIX": ".pvebakery-new", "HOST_KEY_DROPIN": "pvebakery-host-key.conf",
                          "SEAL_DROPIN": "zz-pvebakery-seal.conf", "DATA_LABEL": "pvebakery-data",
                          "CREATED_MARKER": ".pvebakery-created", "BASELINE_HEADER": "pvebakery",
                          "UNIT_PREFIX": "pvebakery",
                          "INSTANCE_PREFIX": "bake", "LOG_PREFIX": "pvebakery", "GUEST_CONFIG_DIR": "/etc/pvebakery",
                          "GUEST_SECRETS": "/etc/pvebakery/secrets", "TEST_SECRETS": "/run/pvebakery/secrets"})

    def test_stderr_lines_start_with_the_log_prefix(self):
        with tempfile.TemporaryDirectory() as t:
            env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", site_config(t), "--root", bakery.TREE,
                                "run", "nope"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(p.stderr, "kt-log: no pipeline nope\n")

    def test_no_module_but_config_spells_a_default_name(self):
        """Every name goes through config: a module that spelled one would ignore the site's."""
        for f in sorted(glob.glob(os.path.join(bakery.REPO, "lib", "pvebakery", "*.py"))):
            if os.path.basename(f) == "config.py":
                continue
            with open(f, encoding="utf-8") as fh:
                code = fh.read()
            for name in CODE_DEFAULTS:
                with self.subTest(file=os.path.basename(f), name=name):
                    self.assertNotIn(name, code)


class InBuild(Helpers, bakery.BuildBase):
    def setUp(self):
        super().setUp()
        use_names(self)

    def test_a_vm_build_names_its_instances_secrets_and_baseline(self):
        self.secret_setup()
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        c = self.calls()
        self.assertIn("qm create 9900 --name ktb-hello-1-build", c)
        self.assertRegex(c, r"qm create \d+ --name ktb-hello-1-test")
        self.assertEqual(self.node()["files"], {f"/run/kt/secrets/{SECRET}": SECRET_TEXT})
        with open(os.path.join(pk.LIB, "baselines", "img-hello-1.0.0-1.files.gz"), "rb") as f:
            head = gzip.decompress(f.read())
        self.assertTrue(head.startswith(b"# kt-baseline baseline v3\n"), head[:40])
        self.assertIn(b"/etc/kt/* /etc/kt/secrets/*", head, "the skips it was taken with")
        self.assertIn("kt-log: img-hello-1.0.0-1 on ", out, "the routine lines too: distribution's")
        self.assert_no_default(c + out + repr(self.node()) + head.decode("utf-8", "replace"))

    def test_the_daily_run_starts_the_sites_units(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            self.assertEqual(pk.daily(self.tree, NOW), ["hello"])
        self.assertEqual(self.node()["started"], ["kt-units@hello.service", "kt-units-refresh.service"])

    def test_the_after_readback_hook_runs_in_the_sites_units(self):
        self.patch("AFTER_READBACK", ("/usr/local/sbin/apply", "--now"))
        log = Log()
        self.assertEqual(pk.apply_now(["hello"], log), 0)
        pk.reapply(log, ["hello"])
        units = [next(x for x in a if x.startswith("--unit=")) for a in self.node()["systemd_run"]]
        self.assertEqual(len(units), 2, units)
        self.assertRegex(units[0], r"^--unit=kt-units-handover-\d+(-\d+)?$")
        self.assertRegex(units[1], r"^--unit=kt-units-reapply-\d+-\d+$")

    def test_each_handovers_hook_runs_in_a_unit_of_its_own(self):
        """https://github.com/sethkor/pvebakery/issues/316: the first swap's unit may still run (its wait timed out)
        as the same run's second swap starts one, and systemd-run refuses a name in use."""
        self.patch("AFTER_READBACK", ("/usr/local/sbin/apply", "--now"))
        for name in ("hello", "other"):
            self.assertEqual(pk.apply_now([name], Log()), 0)
        units = [next(x for x in a if x.startswith("--unit=")) for a in self.node()["systemd_run"]]
        self.assertEqual(len(set(units)), 2, units)

    def assert_no_default(self, text):
        for name in DEFAULTS:
            self.assertNotIn(name, text)


class InLxcBuild(Lxc, bakery.BuildBase):
    def setUp(self):
        super().setUp()
        self.lxc_setUp()
        use_names(self)

    def test_the_seal_and_the_test_instance_use_the_sites_drop_ins(self):
        self.run_it()   # the seal comes before the export, whatever the export does on this system
        build = "\n".join(self.scripts("build"))
        self.assertIn("/run/systemd/journald.conf.d/zz-kt-seal.conf", build)
        self.assertNotIn("@SEAL_DROPIN@", build)
        self.assertIn("/etc/systemd/system/ssl-cert.service.d/kt-units-early.conf", build)
        self.assertNotIn("@SSL_CERT_DROPIN@", build)
        self.assertNotIn("pvebakery-early.conf", build)
        self.assertIn("pct create 9900", self.calls())
        self.assertRegex(self.calls(), r"--hostname ktb-hello-ct-1-build")
        self.assertNotIn("zz-pvebakery-seal.conf", build)


class InRefresh(bakery.RefreshBase):
    def setUp(self):
        super().setUp()
        use_names(self)

    def test_a_same_identity_vm_uses_the_sites_names(self):
        sec = os.path.join(self.d, "priv")
        os.makedirs(sec)
        with open(os.path.join(sec, "s1"), "w", encoding="utf-8") as f:
            f.write("S1-VALUE")
        self.patch("SECRETS_DIR", sec)
        lt = self.tree["launch-templates"]["hello-same"]
        lt.update(ha=True, replicate=True, secrets=["s1"], files=[{"path": "/etc/kt/role", "content": "web\n"}])
        self.enable("hello-same")
        rc, out = self.run_it()
        self.assertEqual(rc, 0, out)
        st = self.node()
        self.assertEqual((st["files"]["/etc/kt/secrets/s1"], st["modes"]["/etc/kt/secrets/s1"]), ("S1-VALUE", "600"))
        self.assertEqual((st["files"]["/etc/kt/role"], st["modes"]["/etc/kt/role"]), ("web\n", "644"))
        c = self.calls()
        self.assertIn("cat > /etc/kt/role.kt-tmp && chmod 644 /etc/kt/role.kt-tmp && mv -f /etc/kt/role.kt-tmp "
                      "/etc/kt/role", c, "a public file goes in by the site's temp name")
        mount = next(sc for n, sc in st["scripts"] if "mkfs.ext4" in sc)
        self.assertIn("mkfs.ext4 -q -L kt-data", mount)
        self.assertIn("echo 'LABEL=kt-data /srv/data ext4 defaults,nofail 0 2' >> /etc/fstab", mount)
        self.assertIn("> '/srv/data/.kt-made'", mount)
        self.assertIn("--comment hello-same (kt-log refresh)", c, "HA and replication")
        self.assertEqual(c.count("(kt-log refresh)"), 2, c)
        for name in DEFAULTS:
            self.assertNotIn(name, c + out + repr(st))


class InLxcRefresh(Lxc, bakery.RefreshBase):
    def setUp(self):
        super().setUp()
        self.lxc_setUp()
        use_names(self)

    def test_a_container_writes_the_sites_names_into_its_root(self):
        g = pk.CtGuest(self.tree["launch-templates"]["hello-ct"], 9011, Log())
        seen = []
        with mock.patch.object(pk.CtGuest, "on_node", lambda s, argv, **kw: seen.append(argv)
                               or subprocess.CompletedProcess(argv, 0, "", "")):
            g.write_rootfs("/rootfs", "write", "/etc/kt/secrets", "s1", "600", content="x", what="secret s1")
        script = seen[0][seen[0].index("-c") + 1]
        self.assertIn('cat > "$1.kt-tmp"', script)
        self.assertIn('mv -f -- "$1.kt-tmp" "$1"', script)
        self.assertNotIn("@TEMP_SUFFIX@", script)
        self.assertNotIn(".pvebakery-new", script)
        self.assertEqual(pk.HOST_KEY_CONF[:2], ("/etc/ssh/sshd_config.d", "kt-host-key.conf"))

    def test_a_containers_data_volume_marker_is_the_sites(self):
        g = pk.CtGuest(dict(self.tree["launch-templates"]["hello-ct"], dataVolume={"mountPoint": "/srv/data"}), 9011,
                       Log())
        seen = []
        with mock.patch.object(pk.CtGuest, "exec", lambda s, script, timeout, *a: seen.append(script)
                               or (0, "2026-10-16T02:00:00Z\n", "")):
            g.mount_data()
        self.assertIn("'/srv/data/.kt-made'", seen[0])
        self.assertNotIn(".pvebakery-created", seen[0])


if __name__ == "__main__":
    unittest.main()
