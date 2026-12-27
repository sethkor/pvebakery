"""install.sh and `pvebakery units`: a release installed under DESTDIR (no package check, no systemd), its symlinks,
the units named for the site's naming.unit_prefix and pointing at the release, older releases pruned to two, the
secret-source wrappers (never over a file pvebakery didn't write), --with-op on stubs of curl, dpkg and apt-get, and
another prefix's timers on a stub systemctl. The default config paths are pointed under the test's directory, so a
run never reads the machine's own /etc/pve."""
import base64
import fcntl
import importlib.util
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk

REPO = bakery.REPO
EXAMPLES = os.path.join(REPO, "examples", "secret-sources")
WRAPPERS = {"pvebakery-op": "pvebakery-op.sh", "pvebakery-op-check": "pvebakery-op-check.py",
            "pvebakery-aws": "pvebakery-aws.py"}
KEY = os.path.join(bakery.FIXTURES, "awstoe-key.gpg")       # a real public key, binary
KEY_FPR = "F6DDE01C869FD63915E55742DEBDC156F5AEBC52"        # its fingerprint (tests/awstoe-validate.sh)
OP_FPR = "3FEF9748469ADBE15DA7CA80AC2D62742012EA22"         # 1Password's, as install.sh pins it
PGPKEY = os.path.join(REPO, "lib", "pvebakery", "pgpkey.py")

_spec = importlib.util.spec_from_file_location("pgpkey", PGPKEY)
pgpkey = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pgpkey)


def armored(data, crc="right"):
    """<data> as an ASCII-armored public key block, as a key server or 1Password publishes one; crc: "right",
    "wrong" or "none"."""
    b = base64.b64encode(data).decode()
    body = "\n".join(b[i:i + 64] for i in range(0, len(b), 64))
    want = pgpkey.crc24(data) ^ (1 if crc == "wrong" else 0)
    tail = "" if crc == "none" else "\n=" + base64.b64encode(want.to_bytes(3, "big")).decode()
    dashes = "-" * 5   # not written out: the site-data scan takes an armor line for key material
    return (f"{dashes}BEGIN PGP PUBLIC KEY BLOCK{dashes}\nComment: a test\n\n{body}{tail}\n"
            f"{dashes}END PGP PUBLIC KEY BLOCK{dashes}\n")


def key_bytes():
    with open(KEY, "rb") as f:
        return f.read()


def search_env(d, root):
    """The config search (pvebakery's and install.sh's) under <root>, never the machine's own /etc/pve: the default
    paths where install.sh looks under DESTDIR, and no cluster-filesystem mount to check."""
    return {"PVEBAKERY_CONFIG_DEFAULT": os.path.join(root, "etc", "pve", "pvebakery", "pvebakery.yaml"),
            "PVEBAKERY_CONFIG_OLD": os.path.join(root, "etc", "pvebakery", "pvebakery.yaml"),
            "PVEBAKERY_CONFIG_MOUNT": os.path.join(d, "no-cluster-filesystem")}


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
        self.env.update(DESTDIR=self.root, PVEBAKERY_CONFIG=conf, **search_env(self.d, self.root))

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

    def stub_systemctl(self, enabled=(), fail_disable=False):
        """A stand-in systemctl (PVEBAKERY_SYSTEMCTL): <enabled> timers are enabled; every call logged."""
        self.sc_log = os.path.join(self.d, "systemctl.log")
        path = os.path.join(self.d, "systemctl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'#!/usr/bin/env bash\necho "$*" >> {self.sc_log}\ncase $1 in\n'
                    f'  is-enabled) [[ " {" ".join(enabled)} " == *" ${{!#}} "* ]] ;;\n'
                    f'  disable) exit {1 if fail_disable else 0} ;;\nesac\n')
        os.chmod(path, 0o755)
        self.env["PVEBAKERY_SYSTEMCTL"] = path

    def systemctl_calls(self):
        with open(self.sc_log, encoding="utf-8") as f:
            return f.read().splitlines()

    def other_prefix(self, prefix="kt-other"):
        """Installed with kt-units, then the config's prefix changed to <prefix>."""
        self.assertEqual(self.install("1.2.3").returncode, 0)
        with open(self.env["PVEBAKERY_CONFIG"], "w", encoding="utf-8") as f:
            f.write(f"naming: {{unit_prefix: {prefix}}}\n")

    def kt_units_lines(self, p):
        return [x for x in p.stdout.splitlines() + p.stderr.splitlines() if "kt-units" in x]

    def test_another_prefixs_enabled_timers_disabled(self):
        self.other_prefix()
        self.stub_systemctl(enabled=("kt-units-daily.timer", "kt-units-summary.timer"))
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.systemctl_calls()
        self.assertIn("disable --now kt-units-daily.timer", calls)
        self.assertIn("disable --now kt-units-summary.timer", calls)
        self.assertEqual(calls[-2:], ["daemon-reload", "enable --now kt-other-daily.timer kt-other-summary.timer"])
        self.assertEqual(self.kt_units_lines(p),
                         ["install.sh: kt-units-daily.timer kt-units-summary.timer from another naming.unit_prefix: "
                          "disabled; remove its units (kt-units*)"], "one line a prefix")

    def test_mixed_states_one_line_a_prefix(self):
        self.other_prefix()
        self.stub_systemctl(enabled=("kt-units-summary.timer",))
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = self.kt_units_lines(p)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("kt-units-summary.timer from another naming.unit_prefix: disabled", lines[0])

    def test_a_failed_disable_isnt_fatal(self):
        self.other_prefix()
        self.stub_systemctl(enabled=("kt-units-daily.timer",), fail_disable=True)
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WARNING: kt-units-daily.timer from another naming.unit_prefix couldn't be disabled", p.stderr)
        self.assertEqual(self.systemctl_calls()[-2:],
                         ["daemon-reload", "enable --now kt-other-daily.timer kt-other-summary.timer"],
                         "the new timers enabled all the same")

    def test_with_no_config_another_prefix_only_warns(self):
        self.assertEqual(self.install("1.2.3").returncode, 0)
        del self.env["PVEBAKERY_CONFIG"]   # and nothing at the default paths (under the test's directory)
        self.stub_systemctl(enabled=("kt-units-daily.timer",))
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WARNING: kt-units-daily.timer from another naming.unit_prefix enabled, and there's no "
                      "/etc/pve/pvebakery/pvebakery.yaml", p.stderr)
        self.assertFalse(any(c.startswith("disable") for c in self.systemctl_calls()), "a working site's timers")
        self.assertIn("they do nothing until /etc/pve/pvebakery/pvebakery.yaml is there", p.stdout)

    def sbin(self, name=""):
        return os.path.join(self.root, "usr", "local", "sbin", name)

    def changed_release(self, version, wrapper):
        """Release <version> whose copy of <wrapper> differs from the repository's."""
        r = release(self.d, version)
        with open(os.path.join(r, "examples", "secret-sources", wrapper), "a", encoding="utf-8") as f:
            f.write(f"# {version}\n")
        return r

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_the_secret_source_wrappers(self):
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        for name, src in WRAPPERS.items():
            self.assertEqual(self.read(self.sbin(name)), self.read(os.path.join(EXAMPLES, src)), name)
            self.assertEqual(os.stat(self.sbin(name)).st_mode & 0o7777, 0o755, name)
        self.assertIn("install.sh: secret-source wrappers in", p.stdout)
        self.assertFalse([f for f in os.listdir(self.sbin()) if f.endswith(".new")])
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("secret-source wrappers in", p.stdout, "nothing to replace")

    def test_wrappers_upgraded_and_copies_made_by_hand_recognised(self):
        self.assertEqual(self.install("1.2.3").returncode, 0)
        self.changed_release("1.2.4", "pvebakery-op.sh")
        p = self.install("1.2.4")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(self.read(self.sbin("pvebakery-op")).endswith(b"# 1.2.4\n"), "the one it wrote, replaced")
        # A copy made by hand, as the docs said before install.sh did it: no record, but a release's copy
        os.remove(os.path.join(self.root, "usr", "local", "lib", "pvebakery", "secret-source-wrappers.sha256"))
        self.changed_release("1.2.5", "pvebakery-op.sh")
        p = self.install("1.2.5")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(self.read(self.sbin("pvebakery-op")).endswith(b"# 1.2.5\n"), p.stdout)
        self.assertNotIn("left alone", p.stdout)

    def test_a_wrapper_pvebakery_didnt_write_is_left_alone(self):
        os.makedirs(self.sbin())
        mine = b"#!/bin/sh\n# my own\n"
        with open(self.sbin("pvebakery-op"), "wb") as f:
            f.write(mine)
        os.symlink("/bin/true", self.sbin("pvebakery-aws"))
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.read(self.sbin("pvebakery-op")), mine)
        self.assertEqual(os.readlink(self.sbin("pvebakery-aws")), "/bin/true")
        self.assertTrue(os.path.isfile(self.sbin("pvebakery-op-check")))
        for name in ("pvebakery-op", "pvebakery-aws"):
            self.assertIn(f"{self.sbin(name)} isn't one pvebakery wrote (or it was changed): left alone", p.stdout)
        # One of ours, changed by hand since: left alone at the next upgrade
        with open(self.sbin("pvebakery-op-check"), "a", encoding="utf-8") as f:
            f.write("# changed here\n")
        self.changed_release("1.2.4", "pvebakery-op-check.py")
        p = self.install("1.2.4")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(self.read(self.sbin("pvebakery-op-check")).endswith(b"# changed here\n"))
        self.assertIn(f"{self.sbin('pvebakery-op-check')} isn't one pvebakery wrote", p.stdout)

    def stub_op_install(self, apt_rc=0):
        """Stubs of curl (the fixture key, armored, in place of 1Password's, and a debsig policy), dpkg, apt-get
        (exiting <apt_rc>) and op, first on PATH; every curl and apt-get call logged (self.op_calls)."""
        bin_ = os.path.join(self.d, "bin")
        os.makedirs(bin_, exist_ok=True)
        self.op_log = os.path.join(self.d, "op.log")
        asc, pol = os.path.join(self.d, "1password.asc"), os.path.join(self.d, "1password.pol")
        with open(asc, "w", encoding="ascii") as f:
            f.write(armored(key_bytes()))
        with open(pol, "w", encoding="utf-8") as f:
            f.write('<Policy><Origin id="AC2D62742012EA22"/></Policy>\n')
        stubs = {
            "curl": f'echo "curl $*" >> {self.op_log}\nwhile (($#)); do case $1 in -o) out=$2; shift 2 ;; '
                    '--proto|--max-time) shift 2 ;; -*) shift ;; *) url=$1; shift ;; esac; done\n'
                    f'case $url in */keys/1password.asc) cp {asc} "$out" ;; */debsig/1password.pol) cp {pol} "$out" ;;'
                    ' *) exit 22 ;; esac\n',
            "dpkg": "echo amd64\n",
            "apt-get": f'echo "apt-get $*" >> {self.op_log}\nexit {apt_rc}\n',
            "op": "echo 2.42.0\n"}
        for name, body in stubs.items():
            with open(os.path.join(bin_, name), "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env bash\n" + body)
            os.chmod(os.path.join(bin_, name), 0o755)
        self.env["PATH"] = bin_ + os.pathsep + self.env.get("PATH", "/usr/bin:/bin")

    def op_calls(self):
        try:
            with open(self.op_log, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_with_op(self):
        self.stub_op_install()
        self.env["PVEBAKERY_OP_KEY_FPR"] = KEY_FPR   # the fixture key in 1Password's place
        p = self.install("1.2.3", "--with-op")
        self.assertEqual(p.returncode, 0, p.stderr)
        keyring = os.path.join(self.root, "usr", "share", "keyrings", "1password-archive-keyring.gpg")
        self.assertEqual(self.read(keyring), key_bytes(), "dearmored, for signed-by")
        debsig = os.path.join(self.root, "usr", "share", "debsig", "keyrings", "AC2D62742012EA22", "debsig.gpg")
        self.assertEqual(self.read(debsig), key_bytes())
        self.assertTrue(os.path.isfile(os.path.join(self.root, "etc", "debsig", "policies", "AC2D62742012EA22",
                                                    "1password.pol")))
        with open(os.path.join(self.root, "etc", "apt", "sources.list.d", "1password.list"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "deb [arch=amd64 signed-by=/usr/share/keyrings/1password-archive-keyring.gpg] "
                                       "https://downloads.1password.com/linux/debian/amd64 stable main\n")
        calls = self.op_calls()
        self.assertTrue(all("--proto =https" in c for c in calls if c.startswith("curl")), calls)
        self.assertIn("apt-get install -y -q 1password-cli", calls)
        self.assertIn("install.sh: op from 1Password's apt repository: 2.42.0", p.stdout)

    def test_with_op_refuses_a_key_that_isnt_the_pinned_one(self):
        self.stub_op_install()   # the fixture key, against 1Password's real fingerprint
        p = self.install("1.2.3", "--with-op")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(f"its fingerprint is {KEY_FPR}, not the pinned {OP_FPR}", p.stderr)
        self.assertIn("op not installed (above); pvebakery 1.2.3 is installed all the same", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.root, "usr", "share", "keyrings")), "no key trusted")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc", "apt")), "no repository")
        self.assertFalse(any(c.startswith("apt-get") for c in self.op_calls()))
        self.assertEqual(os.readlink(os.path.join(self.root, "usr", "local", "lib", "pvebakery", "current")), "1.2.3")

    def test_with_op_when_apt_fails(self):
        """apt-get update failing (say, apt rejecting the key): the files this run added are removed again and named;
        one an earlier --with-op left is kept, as this run rewrote it, and named too."""
        self.stub_op_install(apt_rc=100)
        self.env["PVEBAKERY_OP_KEY_FPR"] = KEY_FPR
        listf = os.path.join(self.root, "etc", "apt", "sources.list.d", "1password.list")
        os.makedirs(os.path.dirname(listf))
        with open(listf, "w", encoding="utf-8") as f:
            f.write("deb an earlier one\n")
        p = self.install("1.2.3", "--with-op")
        self.assertEqual(p.returncode, 1, p.stdout)
        keyring = os.path.join(self.root, "usr", "share", "keyrings", "1password-archive-keyring.gpg")
        debsig = os.path.join(self.root, "usr", "share", "debsig", "keyrings", "AC2D62742012EA22", "debsig.gpg")
        pol = os.path.join(self.root, "etc", "debsig", "policies", "AC2D62742012EA22", "1password.pol")
        for f in (keyring, debsig, pol):
            self.assertFalse(os.path.exists(f), f)
        self.assertIn(f"removed the files it added: {keyring} {debsig} {pol}\n", p.stderr)
        self.assertIn(f"kept the ones that were there before it, as this run rewrote them: {listf}\n", p.stderr)
        with open(listf, encoding="utf-8") as f:
            self.assertEqual(f.read(), "deb [arch=amd64 signed-by=/usr/share/keyrings/1password-archive-keyring.gpg] "
                                       "https://downloads.1password.com/linux/debian/amd64 stable main\n",
                             "this run's content, not the earlier one")
        self.assertIn("op not installed (above); pvebakery 1.2.3 is installed all the same", p.stderr)
        self.assertFalse(any(c.startswith("apt-get install") for c in self.op_calls()))

    def test_the_site_config_it_names(self):
        """With no $PVEBAKERY_CONFIG it looks where pvebakery does (under DESTDIR here): /etc/pve's, then the old
        per-node path, saying which and warning when both are there; with neither it names /etc/pve's. Its Next
        names pvebakery init only when there's no site config yet, as init refuses when one is there."""
        del self.env["PVEBAKERY_CONFIG"]
        pve = os.path.join(self.root, "etc", "pve", "pvebakery", "pvebakery.yaml")
        old = os.path.join(self.root, "etc", "pvebakery", "pvebakery.yaml")
        init = "pvebakery init, as root on the node to be the runner"
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the site config: /etc/pve/pvebakery/pvebakery.yaml, once for every node", p.stdout)
        self.assertIn(init, p.stdout)
        self.assertNotIn("WARNING", p.stderr)
        os.makedirs(os.path.dirname(old))
        with open(old, "w", encoding="utf-8") as f:
            f.write("{}\n")
        p = self.install("1.2.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the site config is /etc/pvebakery/pvebakery.yaml, on this node only: to keep one copy for "
                      "every node, move it to /etc/pve/pvebakery/pvebakery.yaml", p.stdout)
        self.assertIn("the site config: /etc/pvebakery/pvebakery.yaml, the same file on every node, is there "
                      "already: pvebakery check validates it", p.stdout)
        self.assertNotIn(init, p.stdout)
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
        self.assertIn("the site config: /etc/pve/pvebakery/pvebakery.yaml, once for every node, in the cluster "
                      "filesystem, is there already", p.stdout)
        self.assertNotIn(init, p.stdout)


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

    def processes(self, uids=None, cwds=None, **cmdlines):
        """A stand-in /proc (PVEBAKERY_PROC): pid<N>=[argv] each as /proc/<N>/cmdline, and its status's Uid line from
        uids (pid<N>: uid; root's by default; None: no status, as for a process gone since the glob). cwds: {pid<N>:
        its working directory}, as the link /proc/<N>/cwd."""
        proc = os.path.join(self.d, "proc")
        for pid, argv in cmdlines.items():
            os.makedirs(os.path.join(proc, pid[3:]))
            with open(os.path.join(proc, pid[3:], "cmdline"), "wb") as f:
                f.write(b"".join(a.encode() + b"\0" for a in argv))
            if pid in (cwds or {}):
                os.symlink(cwds[pid], os.path.join(proc, pid[3:], "cwd"))
            uid = (uids or {}).get(pid, 0)
            if uid is None:   # gone between /proc's glob and its status read
                continue
            with open(os.path.join(proc, pid[3:], "status"), "w", encoding="utf-8") as f:
                f.write(f"Name:\tx\nUmask:\t0022\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nGid:\t0\t0\t0\t0\n")
        os.makedirs(os.path.join(proc, "self"), exist_ok=True)   # not a pid: never read
        self.env["PVEBAKERY_PROC"] = proc

    def test_the_release_a_running_job_started_from_is_never_pruned(self):
        """A long job from 1.0.0's units, still running while 1.1.0 and then 1.2.0 are installed, keeps 1.0.0."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        self.processes(pid4242=["/usr/bin/python3", "-I", "/usr/local/lib/pvebakery/1.0.0/bin/pvebakery", "run", "x"],
                       pid4243=["sleep", "60"], pid4244=[])
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.0.0", "1.1.0", "1.2.0"])
        self.assertNotIn("removed", p.stdout)
        shutil.rmtree(os.path.join(self.d, "proc"))   # the job ended
        self.processes(pid4243=["sleep", "60"])
        p = self.install("1.3.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.2.0", "1.3.0"])
        self.assertIn("pvebakery 1.0.0 removed", p.stdout)

    def test_a_job_started_by_a_relative_path_is_seen(self):
        """Its command line names no directory: where it was started does (the entry never changes directory)."""
        for v in ("1.0.0", "1.1.0", "1.2.0"):   # 1.0.0 is kept from here: the job below runs from it
            if v == "1.2.0":
                lib = "/usr/local/lib/pvebakery"
                self.processes(cwds={"pid4242": lib + "/1.0.0", "pid4243": "/root", "pid4244": lib + "/1.1.0/docs"},
                               pid4242=["/usr/bin/python3", "-I", "bin/pvebakery", "run", "x"],
                               pid4243=["/usr/bin/python3", "-I", "bin/pvebakery", "run", "x"],   # a checkout's
                               pid4244=["/usr/bin/python3", "-I", "../bin/pvebakery", "run", "y"])
            p = self.install(v)
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.releases(), ["1.0.0", "1.1.0", "1.2.0"])
        p = self.uninstall("1.2.0")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("pvebakery runs on this node (pid 4242 4244)", p.stderr)
        self.assertTrue(os.path.isdir(self.lib("1.0.0")), "nothing removed")

    def test_two_installs_on_a_node_take_turns(self):
        """The first, held in its systemctl daemon-reload, against one started meanwhile, which has all the time it
        needs to run if nothing stops it."""
        log, go = os.path.join(self.d, "order"), os.path.join(self.d, "go")
        envs, hold = [], f"for _ in $(seq 600); do [[ -e {go} ]] && break; sleep 0.1; done"
        for name, wait in (("first", hold), ("second", ":")):
            stub = os.path.join(self.d, f"systemctl-{name}")
            with open(stub, "w", encoding="utf-8") as f:
                f.write(f'#!/usr/bin/env bash\necho "{name} $1" >> {log}\n'
                        f"if [[ $1 == daemon-reload ]]; then {wait}; fi\n")
            os.chmod(stub, 0o755)
            envs.append({**self.env, "PVEBAKERY_SYSTEMCTL": stub})
        runs = [["bash", os.path.join(release(self.d, v), "install.sh")] for v in ("1.0.0", "1.1.0")]

        def lines():
            try:
                with open(log, encoding="utf-8") as f:
                    return f.read().splitlines()
            except FileNotFoundError:
                return []

        def until(done, tries):
            for _ in range(tries):
                if done():
                    return
                time.sleep(0.1)
        first = subprocess.Popen(runs[0], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=envs[0])
        second = None
        try:
            until(lambda: "first daemon-reload" in lines(), 600)
            self.assertIn("first daemon-reload", lines(), "it got there")
            second = subprocess.Popen(runs[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=envs[1])
            until(lambda: second.poll() is not None, 80)
            early = [x for x in lines() if x.startswith("second")]
        finally:
            open(go, "w").close()
            outs = [p.communicate(timeout=120)[0] for p in (first, second) if p]
        self.assertEqual(early, [], "nothing of the second's while the first ran")
        self.assertEqual((first.returncode, second.returncode), (0, 0), outs)
        self.assertEqual([x.split()[0] for x in lines()], ["first"] * 2 + ["second"] * 2, lines())
        self.assertEqual(os.readlink(self.lib("current")), "1.1.0")

    def lock_file(self):
        return os.path.join(self.root, "run", "pvebakery-install.lock")

    def test_an_install_gives_up_on_a_lock_held_too_long(self):
        self.stub_systemctl()
        self.assertEqual(self.install("1.0.0").returncode, 0)
        self.env["PVEBAKERY_LOCK_WAIT"] = "1"
        with open(self.lock_file(), "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            for run in (lambda: self.install("1.1.0"), lambda: self.install("1.0.0", "--rollback"),
                        lambda: self.uninstall("1.0.0")):
                p = run()
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertIn("another install.sh runs on this node: waiting for it", p.stdout)
                self.assertIn("still runs on this node after 1 s", p.stderr)
        self.assertEqual(self.releases(), ["1.0.0"])
        self.assertTrue(self.unit_runs("1.0.0"))
        self.assertEqual(self.install("1.1.0").returncode, 0, "let go: it runs")

    def test_what_systemctl_leaves_running_doesnt_keep_the_lock(self):
        stub, pids = os.path.join(self.d, "systemctl-leaves"), os.path.join(self.d, "left")
        with open(stub, "w", encoding="utf-8") as f:
            f.write(f"#!/usr/bin/env bash\nsleep 60 > /dev/null 2>&1 &\necho $! >> {pids}\n")
        os.chmod(stub, 0o755)
        self.env.update(PVEBAKERY_SYSTEMCTL=stub, PVEBAKERY_LOCK_WAIT="1")
        try:
            for run in (lambda: self.install("1.0.0"), lambda: self.install("1.1.0"),
                        lambda: self.install("1.1.0", "--rollback"), lambda: self.uninstall("1.0.0")):
                p = run()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNotIn("waiting for it", p.stdout)
        finally:
            with open(pids, encoding="utf-8") as f:
                for pid in f.read().split():
                    os.kill(int(pid), signal.SIGKILL)

    def test_an_install_from_a_release_removed_while_it_waited_changes_nothing(self):
        self.assertEqual(self.install("1.0.0").returncode, 0)
        with open(self.lock_file(), "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            p = subprocess.Popen(["bash", self.lib("1.0.0", "install.sh")], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=self.env)
            try:
                self.assertIn("waiting for it", p.stdout.readline())
                shutil.rmtree(self.lib())
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
                err = p.communicate(timeout=120)[1]
        self.assertEqual(p.returncode, 1)
        self.assertIn("is gone, removed by the install.sh this waited for", err)
        self.assertFalse(os.path.exists(self.lib()))

    def test_a_job_whose_release_isnt_known_stops_the_prune(self):
        """A job run through /usr/local/sbin/pvebakery (or current) may run from any release: none is removed."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        self.processes(pid4242=["/usr/bin/python3", "-I", "/usr/local/sbin/pvebakery", "refresh"])
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.0.0", "1.1.0", "1.2.0"])
        self.assertIn("pvebakery 1.0.0 not removed: pvebakery runs through current or /usr/local/sbin/pvebakery "
                      "(pid 4242), so which release it runs from isn't known; an install once none does removes them",
                      p.stdout)

    def test_only_roots_processes_running_the_entry_stop_the_prune(self):
        """An editor open on the entry, or a process that isn't root's (a guest's), doesn't name a release it runs; a
        process gone between the glob and its status read is skipped, not the end of the install."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        self.processes(uids={"pid4243": 100000, "pid4246": None},
                       pid4242=["vim", "/usr/local/sbin/pvebakery"],
                       pid4243=["/usr/bin/python3", "-I", "/usr/local/sbin/pvebakery", "refresh"],
                       pid4244=["watch", "/usr/local/lib/pvebakery/current/bin/pvebakery", "status"],
                       pid4245=["/usr/bin/python3", "-c", "x", "/usr/local/sbin/pvebakery"],
                       pid4246=["/usr/bin/python3", "-I", "/usr/local/sbin/pvebakery", "run", "x"])
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.1.0", "1.2.0"])
        self.assertIn("pvebakery 1.0.0 removed", p.stdout)

    def test_a_python_options_value_isnt_taken_for_the_script(self):
        """`python3 -X dev <entry>` runs the entry, not `dev`: its release stays."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        self.processes(pid4242=["/usr/bin/python3.13", "-X", "dev", "-I",
                                "/usr/local/lib/pvebakery/1.0.0/bin/pvebakery", "run", "x"])
        p = self.install("1.2.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()), ["1.0.0", "1.1.0", "1.2.0"])

    def test_every_way_python_takes_a_value_or_is_named(self):
        """A short-option group ending in W or X (`-IW ignore`), --check-hash-based-pycs MODE, and an interpreter
        named plain `python`: each job's release stays (one release each, so a misread one would be pruned)."""
        entry = "/usr/local/lib/pvebakery/{}/bin/pvebakery"
        self.processes(pid4242=["/usr/bin/python3", "-IW", "ignore", entry.format("1.0.0"), "run", "x"],
                       pid4243=["/usr/bin/python3", "-IX", "dev", entry.format("1.1.0"), "run", "x"],
                       pid4244=["/usr/bin/python3", "--check-hash-based-pycs", "never", entry.format("1.2.0"), "x"],
                       pid4245=["/usr/bin/python", "-I", entry.format("1.3.0"), "refresh"])
        for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"):
            p = self.install(v)
            self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()),
                         ["1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"])
        self.assertNotIn("removed", p.stdout)
        shutil.rmtree(os.path.join(self.d, "proc"))   # the jobs ended; one through /usr/local/sbin still holds the prune
        self.processes(pid4246=["/usr/bin/python", "-IW", "ignore", "/usr/local/sbin/pvebakery"])
        p = self.install("1.6.0")
        self.assertIn("pvebakery 1.0.0 1.1.0 1.2.0 1.3.0 1.4.0 not removed", p.stdout, "-IW's value skipped there too")

    def test_a_value_attached_to_w_or_x_is_not_a_separate_argument(self):
        """-X or -W with its value attached, even one ending in X or W, takes one argument; so does a group whose
        option with a value comes before its end (-IXdev). The script after each is the job's, so its release stays."""
        entry = "/usr/local/lib/pvebakery/{}/bin/pvebakery"
        self.processes(pid4242=["/usr/bin/python3", "-Xpycache_prefix=/var/cache/X", entry.format("1.0.0"), "run"],
                       pid4243=["/usr/bin/python3", "-IXdev", entry.format("1.1.0"), "run", "x"],
                       pid4244=["/usr/bin/python3", "-I", "-WX", entry.format("1.2.0"), "refresh"])
        for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"):
            p = self.install(v)
            self.assertEqual(p.returncode, 0, p.stderr)
        lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        self.assertEqual(sorted(x for x in os.listdir(lib) if x[0].isdigit()),
                         ["1.0.0", "1.1.0", "1.2.0", "1.4.0", "1.5.0"])

    def test_a_bad_version_installs_nothing(self):
        r = release(self.d, "1.0.0")
        with open(os.path.join(r, "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.0\n")
        p = subprocess.run(["bash", os.path.join(r, "install.sh")], capture_output=True, text=True, env=self.env,
                           timeout=120)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not X.Y.Z", p.stderr)
        self.assertFalse(os.path.exists(self.root))

    # --rollback: the older release's own install.sh, from its directory in /usr/local/lib/pvebakery

    def lib(self, *p):
        return os.path.join(self.root, "usr", "local", "lib", "pvebakery", *p)

    def releases(self):
        return sorted(x for x in os.listdir(self.lib()) if x[0].isdigit())

    def unit_runs(self, version):
        """The kt-units services run <version>'s entry."""
        with open(os.path.join(self.root, "etc", "systemd", "system", "kt-units@.service"), encoding="utf-8") as f:
            return f"/{version}/bin/pvebakery run %i\n" in f.read()

    def three_kept(self):
        """1.0.0, 1.1.0 and 1.2.0 kept (1.0.0 because current pointed at it when 1.2.0 was installed), on 1.2.0."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        os.remove(self.lib("current"))
        os.symlink("1.0.0", self.lib("current"))
        self.assertEqual(self.install("1.2.0").returncode, 0)
        self.assertEqual(self.releases(), ["1.0.0", "1.1.0", "1.2.0"])

    def test_rollback_goes_to_the_release_before(self):
        self.three_kept()
        self.stub_systemctl()
        p = self.install("1.2.0", "--rollback")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("rolling back from pvebakery 1.2.0 to 1.1.0, with 1.1.0's own install.sh", p.stdout)
        self.assertEqual(os.readlink(self.lib("current")), "1.1.0", "the newest release older than current")
        sbin = os.path.join(self.root, "usr", "local", "sbin", "pvebakery")
        self.assertEqual(os.path.realpath(sbin), os.path.realpath(self.lib("1.1.0", "bin", "pvebakery")))
        self.assertTrue(self.unit_runs("1.1.0"), "the units rewritten from it")
        self.assertIn("daemon-reload", self.systemctl_calls())
        self.assertIn("1.2.0", self.releases(), "the release rolled back from stays")
        self.assertNotIn("Other nodes", p.stdout, "under DESTDIR, never the other nodes")

    def test_rollback_through_current_offers_the_nodes_with_this_releases_code(self):
        """Run as the docs say, current/install.sh: the other nodes get this release's install-nodes (an older one's has
        no --rollback), though current points at the older release by then."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        p = subprocess.run(["bash", self.lib("current", "install.sh"), "--rollback"], capture_output=True, text=True,
                           env=self.env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.readlink(self.lib("current")), "1.0.0")
        self.assertIn("not offered to the other nodes: "
                      f"{os.path.realpath(self.lib('1.1.0'))}/bin/pvebakery install-nodes --rollback 1.0.0\n", p.stdout)

    def test_rollback_to_a_named_release(self):
        self.three_kept()
        p = self.install("1.2.0", "--rollback", "1.0.0", "--this-node")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.readlink(self.lib("current")), "1.0.0")
        self.assertTrue(self.unit_runs("1.0.0"))
        # Named again, it's the release this node runs: nothing changes here (the other nodes are still offered)
        p = self.install("1.2.0", "--rollback", "1.0.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("this node runs pvebakery 1.0.0 already: its install.sh again", p.stdout)
        self.assertTrue(self.unit_runs("1.0.0"))
        self.assertEqual(os.readlink(self.lib("current")), "1.0.0")

    def test_rollback_with_nothing_to_go_back_to_changes_nothing(self):
        p = self.install("1.0.0", "--rollback")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no release installed to roll back", p.stderr)
        self.assertEqual(self.install("1.0.0").returncode, 0)
        p = self.install("1.0.0", "--rollback")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no release older than 1.0.0", p.stderr)
        self.assertEqual(self.install("1.1.0").returncode, 0)
        for named, why in (("0.9.0", "pvebakery 0.9.0 isn't in"), ("1.2.0", "1.2.0 is newer than this node's 1.1.0")):
            p = self.install("1.1.0", "--rollback", named)
            self.assertEqual(p.returncode, 1, named)
            self.assertIn(why, p.stderr)
        self.assertEqual(os.readlink(self.lib("current")), "1.1.0")
        self.assertTrue(self.unit_runs("1.1.0"))

    def test_rollback_never_goes_back_before_0_3_0(self):
        """Earlier releases' install.sh has no --this-node: by default it's skipped, and named it's refused."""
        for v in ("0.2.9", "1.0.0"):
            self.assertEqual(self.install(v).returncode, 0)
        self.assertEqual(self.releases(), ["0.2.9", "1.0.0"])
        for args, why in ((("--rollback",), "no release older than 1.0.0, and 0.3.0 or later"),
                          (("--rollback", "0.2.9"), "0.2.9 is older than 0.3.0")):
            p = self.install("1.0.0", *args)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn(why, p.stderr)
        self.assertEqual(os.readlink(self.lib("current")), "1.0.0")
        self.assertTrue(self.unit_runs("1.0.0"))

    def test_rollbacks_options(self):
        for args in (("1.0.0",), ("--rollback", "1.0"), ("--rollback", "1.0.0", "1.0.0")):
            p = self.install("1.2.3", *args)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn("install.sh --rollback [X.Y.Z] [--all-nodes | --this-node]", p.stderr, args)
        p = self.install("1.2.3", "--rollback", "--with-op")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--with-op doesn't go with --rollback", p.stderr)
        self.assertFalse(os.path.exists(self.root), "nothing installed")

    def test_rollback_uses_the_site_config_the_units_name(self):
        """Not in the environment: the config a unit's Environment= line names, so the older release's units are named
        from it too (the default search would find none here, and name them pvebakery-*)."""
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        conf = self.env.pop("PVEBAKERY_CONFIG")
        p = self.install("1.1.0", "--rollback")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"the site config the units name: {conf}\n", p.stdout)
        self.assertTrue(self.unit_runs("1.0.0"))
        units = os.listdir(os.path.join(self.root, "etc", "systemd", "system"))
        self.assertFalse([u for u in units if u.startswith("pvebakery")], units)

    def test_rollback_refuses_units_naming_two_site_configs(self):
        self.assertEqual(self.install("1.0.0").returncode, 0)
        other = os.path.join(self.d, "other.yaml")
        with open(other, "w", encoding="utf-8") as f:
            f.write("naming: {unit_prefix: kt-other}\n")
        self.env["PVEBAKERY_CONFIG"] = other
        self.assertEqual(self.install("1.1.0").returncode, 0)   # kt-units' units left, naming site.yaml
        del self.env["PVEBAKERY_CONFIG"]
        p = self.install("1.1.0", "--rollback")
        self.assertEqual(p.returncode, 1)
        self.assertIn("name more than one site config", p.stderr)
        self.assertEqual(os.readlink(self.lib("current")), "1.1.0")


    # --uninstall: pvebakery's own files on this node; never the site config, the tree, the state or the storage

    def units_dir(self):
        return os.path.join(self.root, "etc", "systemd", "system")

    def uninstall(self, version="1.1.0", *args):
        return self.install(version, "--uninstall", *args)

    def test_uninstall_removes_pvebakerys_own_files_and_keeps_the_rest(self):
        self.stub_systemctl()
        for v in ("1.0.0", "1.1.0"):
            self.assertEqual(self.install(v).returncode, 0)
        wrappers = ("pvebakery-op", "pvebakery-op-check", "pvebakery-aws")
        self.assertTrue(all(os.path.isfile(self.sbin(w)) for w in wrappers), "installed, to be removed")
        kept = [os.path.join(self.root, *p) for p in (("etc", "pve", "pvebakery", "pvebakery.yaml"),
                                                      ("etc", "pvebakery", "tree", "pipelines", "x.yml"),
                                                      ("etc", "pve", "priv", "pvebakery", "state.json"),
                                                      ("etc", "systemd", "system", "other.service"))]
        for f in kept:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("not pvebakery's to remove\n")
        p = self.uninstall()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.lexists(self.lib()))
        self.assertFalse(os.path.lexists(self.sbin("pvebakery")))
        self.assertFalse([w for w in wrappers if os.path.lexists(self.sbin(w))])
        self.assertEqual(os.listdir(self.units_dir()), ["other.service"], "only the units pvebakery wrote")
        self.assertTrue(all(os.path.isfile(f) for f in kept),
                        "the site config, the tree, the state and others' units stay")
        calls = self.systemctl_calls()
        self.assertIn("disable --now kt-units-daily.timer", calls)
        self.assertIn("disable --now kt-units-summary.timer", calls)
        self.assertEqual(calls[-1], "daemon-reload", "after the units are gone")
        self.assertIn("install.sh: removed: ", p.stdout)
        self.assertIn("kept: the site config, the tree, /etc/pve/priv/pvebakery", p.stdout)
        self.assertIn("not offered to the other nodes", p.stdout, "under DESTDIR, never the other nodes")
        p = self.uninstall()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("pvebakery isn't installed on this node: nothing to remove", p.stdout, "a second run")

    def test_uninstall_leaves_what_pvebakery_didnt_write(self):
        self.assertEqual(self.install("1.1.0").returncode, 0)
        with open(self.sbin("pvebakery-aws"), "a", encoding="utf-8") as f:
            f.write("# changed by hand\n")
        os.remove(self.sbin("pvebakery"))
        os.symlink("/opt/mine/pvebakery", self.sbin("pvebakery"))
        with open(os.path.join(self.units_dir(), "mine.timer"), "w", encoding="utf-8") as f:
            f.write("[Timer]\nOnCalendar=daily\n")
        p = self.uninstall()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.isfile(self.sbin("pvebakery-aws")))
        self.assertEqual(os.readlink(self.sbin("pvebakery")), "/opt/mine/pvebakery")
        self.assertEqual(os.listdir(self.units_dir()), ["mine.timer"])
        self.assertFalse(os.path.lexists(self.sbin("pvebakery-op")), "an unchanged wrapper goes")
        self.assertIn("left alone: /usr/local/sbin/pvebakery-aws (not one pvebakery wrote, or changed)", p.stdout)
        self.assertIn("left alone: /usr/local/sbin/pvebakery (not the link install.sh makes)", p.stdout)

    def test_uninstall_refuses_while_pvebakery_runs(self):
        self.stub_systemctl()
        self.assertEqual(self.install("1.1.0").returncode, 0)
        self.processes(pid4242=["/usr/bin/python3", "-I", "/usr/local/lib/pvebakery/1.1.0/bin/pvebakery", "run", "x"],
                       pid4243=["sleep", "60"])
        p = self.uninstall()
        self.assertEqual(p.returncode, 1)
        self.assertIn("pvebakery runs on this node (pid 4242)", p.stderr)
        self.assertTrue(os.path.isdir(self.lib("1.1.0")), "nothing removed")
        self.assertNotIn("disable --now kt-units-daily.timer", self.systemctl_calls(), "nor any timer disabled")

    def test_uninstall_looks_again_once_the_timers_are_disabled(self):
        """A run a timer started just before it was disabled: found by the second look, and nothing removed."""
        self.assertEqual(self.install("1.1.0").returncode, 0)
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        self.env["PVEBAKERY_PROC"] = proc   # none running at the first look
        stub = os.path.join(self.d, "systemctl")
        argv = "".join(a + "\\0" for a in ("/usr/bin/python3", "-I", "/usr/local/lib/pvebakery/1.1.0/bin/pvebakery",
                                             "run", "x"))
        with open(stub, "w", encoding="utf-8") as f:
            f.write(f'#!/usr/bin/env bash\nif [[ $1 == disable ]]; then mkdir -p {proc}/4242\n'
                    f"  printf '{argv}' > {proc}/4242/cmdline\n"
                    f"  printf 'Uid:\\t0\\t0\\t0\\t0\\n' > {proc}/4242/status\nfi\n")
        os.chmod(stub, 0o755)
        self.env["PVEBAKERY_SYSTEMCTL"] = stub
        p = self.uninstall()
        self.assertEqual(p.returncode, 1)
        self.assertIn("a pvebakery run started (pid 4242), with the timers now disabled", p.stderr)
        self.assertTrue(os.path.isdir(self.lib("1.1.0")), "nothing removed")
        self.assertIn("kt-units-daily.timer", os.listdir(self.units_dir()))

    def test_uninstall_removes_every_prefixs_units(self):
        self.other_prefix()   # kt-units' units from 1.2.3, then the config says kt-other
        self.assertEqual(self.install("1.2.4").returncode, 0)
        units = os.listdir(self.units_dir())
        self.assertTrue(any(u.startswith("kt-units") for u in units) and any(u.startswith("kt-other") for u in units))
        p = self.uninstall("1.2.4")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.listdir(self.units_dir()), [])

    def test_uninstall_stops_at_a_timer_that_wont_disable(self):
        self.assertEqual(self.install("1.1.0").returncode, 0)
        self.stub_systemctl(fail_disable=True)
        p = self.uninstall()
        self.assertEqual(p.returncode, 1)
        self.assertIn("couldn't be disabled", p.stderr)
        self.assertTrue(os.path.isdir(self.lib("1.1.0")))
        self.assertIn("kt-units-daily.timer", os.listdir(self.units_dir()))

    def test_uninstall_run_from_the_installed_release(self):
        """current/install.sh --uninstall removes the directory it runs from."""
        self.assertEqual(self.install("1.1.0").returncode, 0)
        p = subprocess.run(["bash", self.lib("current", "install.sh"), "--uninstall"], capture_output=True, text=True,
                           env=self.env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.lexists(self.lib()))
        self.assertIn("kept: the site config", p.stdout, "it ran to the end")

    def test_uninstalls_options(self):
        for args, why in ((("--rollback",), "--uninstall goes with neither --rollback nor --with-op"),
                          (("--with-op",), "--uninstall goes with neither --rollback nor --with-op"),
                          (("1.0.0",), "install.sh --uninstall [--all-nodes | --this-node]")):
            p = self.uninstall("1.2.3", *args)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn(why, p.stderr)
        self.assertFalse(os.path.exists(self.root), "nothing installed or removed")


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
        """A build or refresh may run its job's maximum plus the lock's wait, and a build the wait to publish too;
        systemd's stop never cuts a put-back."""
        u = pk.render("kt-units", "/x", None)
        # A build's longest wait for the library ends LOCK_WAIT after JOB_MAX is up (take_library); then it publishes
        build = 2 * pk.LOCK_WAIT + pk.JOB_MAX + pk.PUBLISH_TIME
        self.assertGreater(pk.PUBLISH_TIME, 2 * pk.DISTRIBUTE_BUDGET, "its copies, and time for its guests")
        for name, least in (("kt-units@.service", build), ("kt-units-refresh.service", pk.JOB_MAX + pk.LOCK_WAIT)):
            with self.subTest(unit=name):
                start = int(u[name].split("TimeoutStartSec=")[1].split("min")[0])
                stop = int(u[name].split("TimeoutStopSec=")[1].split("min")[0])
                self.assertGreaterEqual(start * 60, least)
                self.assertGreaterEqual(stop * 60, pk.PUT_BACK_WORST)
                self.assertIn("\nKillMode=mixed\n", u[name], "a stop never signals the put-back's own calls")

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
            with mock.patch("builtins.open", flaky), \
                    mock.patch.object(pk.module("units"), "render", lambda: {k: "new\n" for k in before}):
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


class PgpKey(unittest.TestCase):
    """pgpkey.py, which install.sh --with-op runs on 1Password's key: a v4 fingerprint (checked against a real key's
    published one), the armor's checksum, and the keys it refuses, writing nothing."""

    def check(self, text, fpr=KEY_FPR):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src, out = os.path.join(d, "key.asc"), os.path.join(d, "key.gpg")
        with open(src, "w", encoding="ascii") as f:
            f.write(text)
        p = subprocess.run([sys.executable, "-I", PGPKEY, src, fpr, out], capture_output=True, text=True, timeout=60)
        got = None
        if os.path.exists(out):
            with open(out, "rb") as f:
                got = f.read()
        return p.returncode, p.stderr, got

    def test_a_real_keys_fingerprint(self):
        self.assertEqual(pgpkey.fingerprint(key_bytes()), KEY_FPR)
        rc, err, out = self.check(armored(key_bytes()))
        self.assertEqual((rc, out), (0, key_bytes()), err)
        rc, err, out = self.check(armored(key_bytes(), crc="none"))
        self.assertEqual((rc, out), (0, key_bytes()), "the checksum line is optional")

    def test_refused(self):
        data = key_bytes()
        secret = bytes([0x95, 0x00, 0x01, 0x04])   # an old-format secret-key packet (tag 5)
        for text, fpr, why in ((armored(data), OP_FPR, f"its fingerprint is {KEY_FPR}, not the pinned {OP_FPR}"),
                               (armored(data, crc="wrong"), KEY_FPR, "checksum doesn't match"),
                               (armored(data + data), KEY_FPR, "not one primary public key"),
                               (armored(data + secret), KEY_FPR, "secret key"),
                               (armored(data + bytes([0x9C, 0x01, 0x04])), KEY_FPR, "secret key"),   # tag 7: subkey
                               (armored(data[:40]), KEY_FPR, "cut short"),
                               ("not a key\n", KEY_FPR, "not one ASCII-armored public key block"),
                               (armored(data), "abc", "isn't 40 hex digits")):
            with self.subTest(why=why):
                rc, err, out = self.check(text, fpr)
                self.assertEqual((rc, out), (1, None), err)
                self.assertIn(why, err)


if __name__ == "__main__":
    unittest.main()
