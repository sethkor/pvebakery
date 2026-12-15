"""install.sh and `pvebakery units`: a release installed under DESTDIR (no package check, no systemd), its symlinks,
the units named for the site's naming.unit_prefix and pointing at the release, and older releases pruned to two."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk

REPO = bakery.REPO


def release(d, version):
    """A release tree as the tarball unpacks it, with VERSION <version>, in <d>/pvebakery-v<version>."""
    r = os.path.join(d, f"pvebakery-v{version}")
    os.makedirs(r)
    for f in ("bin", "lib", "install.sh", "LICENSE", "NOTICE", "README.md", "examples"):
        src = os.path.join(REPO, f)
        (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, os.path.join(r, f))
    with open(os.path.join(r, "VERSION"), "w", encoding="utf-8") as f:
        f.write(version + "\n")
    return r


class Install(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d, self.root = t.name, os.path.join(t.name, "root")
        conf = os.path.join(self.d, "site.yaml")
        with open(conf, "w", encoding="utf-8") as f:
            f.write("naming: {unit_prefix: kt-units}\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PVEBAKERY_")}
        self.env.update(DESTDIR=self.root, PVEBAKERY_CONFIG=conf)

    def install(self, version, *args):
        r = os.path.join(self.d, f"pvebakery-v{version}")   # made once: a test may install it again
        return subprocess.run(["bash", os.path.join(r if os.path.isdir(r) else release(self.d, version), "install.sh"),
                               *args],
                              capture_output=True, text=True, env=self.env, timeout=120)

    def test_another_prefixs_units_named_once(self):
        self.assertEqual(self.install("1.2.3").returncode, 0)
        with open(self.env["PVEBAKERY_CONFIG"], "w", encoding="utf-8") as f:
            f.write("naming: {unit_prefix: kt-other}\n")
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("kt-units* units are from another naming.unit_prefix"), 1, p.stdout)

    def test_the_site_config_it_names(self):
        """With no $PVEBAKERY_CONFIG it looks where pvebakery does (under DESTDIR here): /etc/pve's, then the old
        per-node path, saying which and warning when both are there; with neither it names /etc/pve's."""
        del self.env["PVEBAKERY_CONFIG"]
        pve = os.path.join(self.root, "etc", "pve", "pvebakery", "pvebakery.yaml")
        old = os.path.join(self.root, "etc", "pvebakery", "pvebakery.yaml")
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the site config: /etc/pve/pvebakery/pvebakery.yaml, once for every node", p.stdout)
        self.assertNotIn("WARNING", p.stderr)
        os.makedirs(os.path.dirname(old))
        with open(old, "w", encoding="utf-8") as f:
            f.write("{}\n")
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the site config is /etc/pvebakery/pvebakery.yaml, on this node only: to keep one copy for "
                      "every node, move it to /etc/pve/pvebakery/pvebakery.yaml", p.stdout)
        self.assertNotIn("WARNING", p.stderr)
        os.makedirs(os.path.dirname(pve))
        with open(pve, "w", encoding="utf-8") as f:
            f.write("{}\n")
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WARNING: /etc/pvebakery/pvebakery.yaml is never read while /etc/pve/pvebakery/pvebakery.yaml "
                      "is there: remove it, on every node", p.stderr)
        self.assertNotIn("on this node only", p.stdout)
        os.remove(old)
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("WARNING", p.stderr)

    def test_its_options(self):
        p = self.install("1.2.3", "--other")
        self.assertEqual(p.returncode, 1)
        self.assertIn("usage: install.sh [--all-nodes | --this-node]", p.stderr)
        self.assertFalse(os.path.exists(self.root), "nothing installed")
        p = self.install("1.2.3", "--all-nodes", "--this-node")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--all-nodes or --this-node, not both", p.stderr)
        for opt in ("--this-node", "--all-nodes"):
            p = self.install("1.2.3", opt)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("Other nodes", p.stdout, "under DESTDIR, never the other nodes")

    def test_a_release_its_links_and_its_units(self):
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(os.readlink(os.path.join(lib, "current")), "1.2.3")
        sbin = os.path.join(self.root, "usr", "local", "sbin", "pvebakery")
        self.assertEqual(os.path.realpath(sbin), os.path.realpath(os.path.join(lib, "1.2.3", "bin", "pvebakery")))
        with open(os.path.join(lib, "1.2.3", "VERSION"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "1.2.3")
        self.assertFalse(os.path.exists(os.path.join(lib, "1.2.3", "tests")), "the tests aren't installed")
        units = os.path.join(self.root, "etc", "systemd", "system")
        self.assertEqual(sorted(os.listdir(units)), ["kt-units-daily.service", "kt-units-daily.timer",
                                                      "kt-units-refresh.service", "kt-units-summary.service",
                                                      "kt-units-summary.timer", "kt-units@.service"])
        with open(os.path.join(units, "kt-units@.service"), encoding="utf-8") as f:
            unit = f.read()
        exe = os.path.join(os.path.realpath(lib), "1.2.3", "bin", "pvebakery")
        self.assertIn(f"ExecStart=/usr/bin/python3 -I {exe} run %i\n", unit)
        self.assertIn("pvebakery 1.2.3", unit)
        self.assertIn(f'Environment="PVEBAKERY_CONFIG={self.env["PVEBAKERY_CONFIG"]}"\n', unit,
                      "the config the names came from")
        self.assertIn("pvebakery storage", p.stdout, "it says what's left")

    def test_upgrades_keep_the_two_newest(self):
        for v in ("1.0.0", "1.1.0", "1.10.0"):
            p = self.install(v)
            self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.1.0", "1.10.0"])
        self.assertEqual(os.readlink(os.path.join(lib, "current")), "1.10.0", "1.10 sorts after 1.1")
        self.assertIn("pvebakery 1.0.0 removed", p.stdout)

    def test_the_release_current_pointed_at_is_never_pruned(self):
        """A rollback points current at an older release: the next install keeps it (its units, a job, run from it)."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        os.remove(os.path.join(lib, "current"))
        os.symlink("1.0.0", os.path.join(lib, "current"))   # rolled back by hand
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.0.0", "1.1.0", "1.2.0"])

    def test_the_release_the_live_units_run_is_never_pruned(self):
        """A rollback by hand that ran an older release's `units` (current not moved) keeps that release too."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        p = subprocess.run([sys.executable, "-I", os.path.join(lib, "1.0.0", "bin", "pvebakery"), "units",
                            os.path.join(self.root, "etc", "systemd", "system")], capture_output=True, text=True,
                           env=self.env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("1.0.0", os.listdir(lib), "the units ran it until 1.2.0's were written")

    def test_a_bad_version_installs_nothing(self):
        r = release(self.d, "1.0.0")
        with open(os.path.join(r, "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.0\n")
        p = subprocess.run(["bash", os.path.join(r, "install.sh")], capture_output=True, text=True, env=self.env,
                           timeout=120)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not X.Y.Z", p.stderr)
        self.assertFalse(os.path.exists(self.root))


class Units(unittest.TestCase):
    def test_named_for_the_unit_prefix_with_the_daily_runs_contract(self):
        u = pk.render("kt-units", "/opt/pb/bin/pvebakery")
        self.assertEqual(set(u), {"kt-units@.service", "kt-units-refresh.service", "kt-units-daily.service",
                                  "kt-units-daily.timer", "kt-units-summary.service", "kt-units-summary.timer"})
        # what schedule.daily starts: <unit_prefix>@<pipeline>.service and <unit_prefix>-refresh.service
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/pb/bin/pvebakery run %i\n", u["kt-units@.service"])
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/pb/bin/pvebakery refresh\n", u["kt-units-refresh.service"])
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/pb/bin/pvebakery daily\n", u["kt-units-daily.service"])
        self.assertIn("OnCalendar=*-*-* 02:15\nOnCalendar=*-*-* 03:00\n", u["kt-units-daily.timer"])
        self.assertIn("OnCalendar=Mon *-*-* 09:00\n", u["kt-units-summary.timer"])
        for name in ("kt-units-daily.timer", "kt-units-summary.timer"):
            self.assertIn("WantedBy=timers.target", u[name])

    def test_each_service_runs_with_the_config_the_names_came_from(self):
        u = pk.render("kt-units", "/opt/pb/bin/pvebakery", "/srv/site.yaml")
        for name, text in u.items():
            with self.subTest(unit=name):
                self.assertEqual('Environment="PVEBAKERY_CONFIG=/srv/site.yaml"\n' in text, name.endswith(".service"))
        self.assertNotIn("Environment=", "".join(pk.render("kt-units", "/x", None).values()), "no file: no line")
        with tempfile.TemporaryDirectory() as d:
            pve, old = os.path.join(d, "pve.yaml"), os.path.join(d, "old.yaml")
            with mock.patch.object(pk, "CONFIG_DEFAULT", pve), mock.patch.object(pk, "CONFIG_OLD", old):
                for path in (old, pve):   # the old one alone, then both: each time the one the search finds
                    with open(path, "w", encoding="utf-8") as f:
                        f.write("{}\n")
                    self.assertNotIn("Environment=", "".join(pk.render("kt-units", "/x", path).values()),
                                     f"{path}: found by the service itself, so the config can move")
                self.assertIn(f'Environment="PVEBAKERY_CONFIG={old}"\n',
                              pk.render("kt-units", "/x", old)["kt-units@.service"],
                              "the old path named outright while /etc/pve's would be found instead")
        self.assertIn('Environment="PVEBAKERY_CONFIG=/srv/100%%/site.yaml"\n',
                      pk.render("kt-units", "/x", "/srv/100%/site.yaml")["kt-units@.service"], "% is a specifier")
        for bad in ('/srv/a"b.yaml', "/srv/a\\b.yaml", "/srv/a\nb.yaml"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                pk.render("kt-units", "/x", bad)

    def test_an_entry_systemd_would_misread_is_refused(self):
        for bad in ("/opt/my pb/bin/pvebakery", "/opt/100%/bin/pvebakery", "/opt/a'b/bin/pvebakery", "/opt/$x/bin/pb"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                pk.render("kt-units", bad, None)

    def test_the_limits_come_from_the_code(self):
        """A build or refresh may run its job's maximum plus the lock's wait; systemd's stop never cuts a put-back."""
        u = pk.render("kt-units", "/x", None)
        for name in ("kt-units@.service", "kt-units-refresh.service"):
            with self.subTest(unit=name):
                start = int(u[name].split("TimeoutStartSec=")[1].split("min")[0])
                stop = int(u[name].split("TimeoutStopSec=")[1].split("min")[0])
                self.assertGreaterEqual(start * 60, pk.JOB_MAX + pk.LOCK_WAIT)
                self.assertGreaterEqual(stop * 60, pk.PUT_BACK_WORST)

    def test_a_unit_pvebakery_didnt_write_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            mine = os.path.join(d, "pvebakery-refresh.service")
            with open(mine, "w", encoding="utf-8") as f:
                f.write("[Service]\nExecStart=/usr/local/bin/my-own\n")
            env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "units", d],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 1)
            self.assertIn("pvebakery-refresh.service", p.stderr)
            self.assertIn("weren't written by pvebakery units: nothing written", p.stderr)
            self.assertEqual(os.listdir(d), ["pvebakery-refresh.service"], "none of the others either")
            with open(mine, encoding="utf-8") as f:
                self.assertIn("my-own", f.read())

    def test_a_failed_write_leaves_the_units_as_they_were(self):
        """Every file is written before any is renamed: an I/O error partway leaves no unit switched, no .new left."""
        with tempfile.TemporaryDirectory() as d:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(pk.write(d), 0)

            def read_all():
                out = {}
                for f in os.listdir(d):
                    with open(os.path.join(d, f), encoding="utf-8") as fh:
                        out[f] = fh.read()
                return out
            before = read_all()
            real, n = open, [0]

            def flaky(path, *a, **kw):
                if str(path).endswith(".new"):
                    n[0] += 1
                    if n[0] == 4:
                        raise OSError(28, "No space left on device")
                return real(path, *a, **kw)
            with mock.patch("builtins.open", flaky), mock.patch.object(pk, "render",
                                                                        lambda: {k: "new\n" for k in before}):
                self.assertEqual(pk.write(d), 1)
            self.assertEqual(read_all(), before)

    def test_the_command_writes_them(self):
        with tempfile.TemporaryDirectory() as d:
            env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "units", d],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(os.path.join(d, "pvebakery@.service"), p.stdout)
            self.assertEqual(len(os.listdir(d)), 6)
            p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "units", d],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 0, "its own units it rewrites")


if __name__ == "__main__":
    unittest.main()
