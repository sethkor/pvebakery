"""`pvebakery install-nodes` (install.sh's last step) on a stub cluster: node1 is this node; node2 online with no
release, node3 offline, node4 online but unreachable over SSH. Every "node" is this machine (stubpve's local-ssh), its
install under DESTDIR: the release is sent, checked against its sha256 and installed by its own install.sh --this-node;
a node on this release or a newer one is left alone; without --all and without a terminal nothing is installed; a
node that fails is named and the exit is 1."""
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import bakery
from bakery import pk
from stubpve import Stub
from test_install import release, search_env


class InstallNodes(unittest.TestCase):
    def setUp(self):
        self.stub = Stub.for_test(self, kind="cluster",
                                  state={"nodes": {"node1": "online", "node2": "online", "node3": "offline",
                                                   "node4": "online"}, "files": {}})
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d, self.root = t.name, os.path.join(t.name, "root")
        self.lib = os.path.join(self.root, "usr", "local", "lib", "pvebakery")
        conf = os.path.join(self.d, "site.yaml")
        with open(conf, "w", encoding="utf-8") as f:
            f.write("naming: {unit_prefix: kt-units}\n")
        # node4: no SSH to it; every other node is this machine
        self.ssh = os.path.join(self.d, "ssh")
        with open(self.ssh, "w", encoding="utf-8") as f:
            f.write('#!/usr/bin/env bash\nfor a; do [[ $a == root@node4 ]] && { echo "unreachable" >&2; exit 255; }; '
                    'done\nunset PVEBAKERY_CONFIG   # as a real ssh: only what the command line sets\n'
                    f'exec {self.stub.path("local-ssh")} "$@"\n')
        os.chmod(self.ssh, 0o755)
        self.stub.activate(self)
        env = mock.patch.dict(os.environ, {"DESTDIR": self.root, "PVEBAKERY_CONFIG": conf, "PVEBAKERY_NODE": "node1",
                                           **search_env(self.d, self.root)})
        env.start()
        self.addCleanup(env.stop)
        bakery.patch(self, "SSH", self.ssh)
        bakery.patch(self, "INSTALL_LIB", self.lib)
        bakery.patch(self, "RELEASE", release(self.d, "1.2.3"))
        bakery.patch(self, "is_root", lambda: True, "nodeinstall")
        bakery.patch(self, "CONFIG_FILE", conf)   # the config this run read (--config or $PVEBAKERY_CONFIG)
        self.conf = conf
        self.stub.in_process(self, pk)

    def main(self, *argv, tty=False, answer=None):
        out, err = io.StringIO(), io.StringIO()
        inp = mock.Mock(isatty=lambda: tty)
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err), mock.patch.object(sys, "stdin", inp), \
                mock.patch("builtins.input", lambda prompt: answer):
            rc = pk.main(["install-nodes", *argv])
        return rc, out.getvalue() + err.getvalue()

    def installed(self):
        try:
            return os.readlink(os.path.join(self.lib, "current"))
        except FileNotFoundError:
            return None

    def test_all_installs_on_the_nodes_without_it(self):
        rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.installed(), "1.2.3", out)
        self.assertRegex(out, r"node2\s+not installed\s+install")
        self.assertRegex(out, r"node3\s+offline\s+skipped")
        self.assertRegex(out, r"node4\s+unreachable\s+skipped")
        self.assertNotRegex(out, r"^\s+node1\s", "this node isn't offered")
        self.assertIn("node2: install.sh: pvebakery 1.2.3", out, "its install.sh's own lines")
        self.assertNotIn("Next, once per cluster", out, "the what's-next text is this node's")
        self.assertIn("installed on node2", out)
        self.assertTrue(os.path.isfile(os.path.join(self.lib, "1.2.3", "install.sh")),
                        "an installed release carries its install.sh, for the next node")
        self.assertTrue(os.path.isfile(os.path.join(self.root, "etc", "systemd", "system", "kt-units-daily.timer")),
                        "the node's units are named from the config this run read, passed on the command line")

    def timers(self):
        units = os.path.join(self.root, "etc", "systemd", "system")
        return sorted(f for f in os.listdir(units) if f.endswith(".timer"))

    def test_config_given_relative_is_passed_absolute(self):
        """--config site.yaml (relative, not in the environment): the other node is given its absolute path."""
        os.environ.pop("PVEBAKERY_CONFIG")
        bakery.patch(self, "CONFIG_FILE", "site.yaml")
        cwd = os.getcwd()
        os.chdir(self.d)
        self.addCleanup(os.chdir, cwd)
        rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.timers(), ["kt-units-daily.timer", "kt-units-summary.timer"], out)

    def test_config_at_a_default_path_isnt_passed(self):
        """A config at a default path: the other node finds it by itself, so the command line names none (that node's
        units are the default's here, as it has no config at either default path)."""
        bakery.patch(self, "CONFIG_DEFAULT", self.conf)
        rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.timers(), ["pvebakery-daily.timer", "pvebakery-summary.timer"], out)

    def test_no_terminal_and_no_all_installs_nothing(self):
        rc, out = self.main()
        self.assertEqual(rc, 0, out)
        self.assertIsNone(self.installed())
        self.assertIn("not installed on node2: to install it there, run pvebakery install-nodes --all-nodes", out)

    def test_root_only(self):
        bakery.patch(self, "is_root", lambda: False, "nodeinstall")
        rc, out = self.main("--all-nodes")
        self.assertEqual((rc, self.installed()), (1, None), out)
        self.assertIn("needs root", out)
        self.assertNotIn("unreachable", out, "refused before any node is probed")

    def test_asks_first(self):
        rc, out = self.main(tty=True, answer="n")
        self.assertEqual((rc, self.installed()), (0, None), out)
        rc, out = self.main(tty=True, answer="y")
        self.assertEqual((rc, self.installed()), (0, "1.2.3"), out)

    def test_same_or_newer_release_left_alone(self):
        for have, what in (("1.2.3", "up to date"), ("1.10.0", "left alone")):
            os.makedirs(os.path.join(self.lib, have), exist_ok=True)
            with open(os.path.join(self.lib, have, "VERSION"), "w", encoding="utf-8") as f:
                f.write(have + "\n")
            if os.path.lexists(os.path.join(self.lib, "current")):
                os.remove(os.path.join(self.lib, "current"))
            os.symlink(have, os.path.join(self.lib, "current"))
            rc, out = self.main("--all-nodes")
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, rf"node2\s+{have}\s+{what}")
            self.assertNotIn("== node2", out, "nothing sent")

    def test_with_op_offers_the_nodes_on_this_release_too(self):
        """--with-op: each node's install.sh runs with it, and a node already on this release is offered, for op (the
        remote install recorded, not run: its --with-op would download)."""
        os.makedirs(os.path.join(self.lib, "1.2.3"))
        with open(os.path.join(self.lib, "1.2.3", "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.2.3\n")
        os.symlink("1.2.3", os.path.join(self.lib, "current"))
        sent = []
        bakery.patch(self, "remote_install", lambda node, version, data, with_op=False:
                     sent.append((node, version, with_op)) or (True, "install.sh: ok\n"))
        rc, out = self.main("--all-nodes", "--with-op")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"node2\s+1\.2\.3\s+up to date: install\.sh --with-op, for op")
        self.assertEqual(sent, [("node2", "1.2.3", True)])
        sent.clear()
        rc, out = self.main("--all-nodes")
        self.assertRegex(out, r"node2\s+1\.2\.3\s+up to date\n")
        self.assertEqual(sent, [], "without --with-op, nothing to do there")

    def test_with_op_reaches_the_nodes_install_sh(self):
        """The remote script runs install.sh --this-node --with-op."""
        scripts = []

        def run(argv, **kw):
            scripts.append(argv[-1])
            return mock.Mock(returncode=0, stdout=b"install.sh: ok\n")
        with mock.patch.object(pk.module("nodeinstall").subprocess, "run", run):
            ok, _ = pk.remote_install("node2", "1.2.3", b"data", with_op=True)
        self.assertTrue(ok)
        self.assertTrue(scripts[0].endswith('/pvebakery-v1.2.3/install.sh" --this-node --with-op'), scripts[0])

    def test_older_release_upgraded(self):
        os.makedirs(os.path.join(self.lib, "1.2.0"))
        with open(os.path.join(self.lib, "1.2.0", "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.2.0\n")
        os.symlink("1.2.0", os.path.join(self.lib, "current"))
        rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"node2\s+1\.2\.0\s+upgrade")
        self.assertEqual(self.installed(), "1.2.3")

    def test_a_failed_node_is_named_and_the_exit_is_1(self):
        with open(os.path.join(pk.RELEASE, "install.sh"), "a", encoding="utf-8") as f:
            f.write('\necho "broken on purpose" >&2; exit 3\n')
        rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 1, out)
        self.assertIn("node2: broken on purpose", out, "all of a failed node's output")
        self.assertIn("FAILED on node2", out)

    def test_a_corrupted_copy_never_runs(self):
        real = pk.module("nodeinstall").subprocess.run

        def corrupt(argv, input=None, **kw):
            return real(argv, input=input[:-1] + b"x" if input else input, **kw)
        with mock.patch.object(pk.module("nodeinstall").subprocess, "run", corrupt):
            rc, out = self.main("--all-nodes")
        self.assertEqual(rc, 1, out)
        self.assertIsNone(self.installed(), "install.sh never ran")
        self.assertIn("FAILED on node2", out)

    def test_a_named_node_installs_without_asking(self):
        """The weekly summary's fix for release skew: `pvebakery install-nodes NODE`, with no terminal."""
        rc, out = self.main("node2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.installed(), "1.2.3", out)
        self.assertIn("installed on node2", out)
        self.assertNotRegex(out, r"node[34]\s", "only the node named")

    def test_a_named_node_offline_is_skipped(self):
        rc, out = self.main("node3")
        self.assertEqual(rc, 0, out)
        self.assertIsNone(self.installed(), out)
        self.assertRegex(out, r"node3\s+offline\s+skipped")

    def test_a_name_that_isnt_another_node_is_refused(self):
        for name in ("node1", "node9"):
            rc, out = self.main("node2", name)
            self.assertEqual(rc, 1, out)
            self.assertIn(f"not another node of this cluster: {name}", out)
            self.assertIsNone(self.installed(), "nothing installed")

    # --rollback X.Y.Z (install.sh --rollback): that release, from INSTALL_LIB, to the nodes on a newer one

    def on(self, have, full=False):
        """This machine's "node" on <have> (None: none), with <have>'s VERSION only, or with full: all of it."""
        if os.path.lexists(os.path.join(self.lib, "current")):
            os.remove(os.path.join(self.lib, "current"))
        if have is None:
            return
        if full:
            shutil.copytree(release(self.d, have), os.path.join(self.lib, have))
        else:
            os.makedirs(os.path.join(self.lib, have), exist_ok=True)
            with open(os.path.join(self.lib, have, "VERSION"), "w", encoding="utf-8") as f:
                f.write(have + "\n")
        os.symlink(have, os.path.join(self.lib, "current"))

    def test_rollback_rolls_back_the_nodes_on_a_newer_release(self):
        self.on("1.2.0", full=True)
        self.on("1.2.3")
        rc, out = self.main("--rollback", "1.2.0")
        self.assertEqual((rc, self.installed()), (0, "1.2.3"), out)
        self.assertIn("not rolled back on node2: to roll them back, run "
                      f"{os.path.join(pk.RELEASE, 'install.sh')} --rollback 1.2.0 --all-nodes", out)
        rc, out = self.main("--all-nodes", "--rollback", "1.2.0")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"node2\s+1\.2\.3\s+roll back")
        self.assertRegex(out, r"node3\s+offline\s+skipped: once it's back, run ")
        self.assertIn(f"run {os.path.join(pk.RELEASE, 'install.sh')} --rollback 1.2.0 again", out)
        self.assertIn("== node2: rolling back to pvebakery 1.2.0", out)
        self.assertIn("rolled back to pvebakery 1.2.0 on node2", out)
        self.assertEqual(self.installed(), "1.2.0", "1.2.0's own install.sh ran there")

    def test_rollback_leaves_the_nodes_on_it_or_older_or_none_alone(self):
        self.on("1.2.0", full=True)
        sent = []
        bakery.patch(self, "remote_install", lambda node, version, data, with_op=False:
                     sent.append(node) or (True, ""))
        for have, what in ((None, r"not installed\s+left alone"), ("1.1.0", r"1\.1\.0\s+left alone: older"),
                           ("1.2.0", r"1\.2\.0\s+up to date")):
            self.on(have)
            rc, out = self.main("--all-nodes", "--rollback", "1.2.0")
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, rf"node2\s+{what}")
        self.assertEqual(sent, [], "nothing sent")

    def test_rollback_to_a_release_not_kept_or_too_old_or_with_op_is_refused(self):
        self.on("0.2.9")
        self.on("1.2.0", full=True)
        for args, why in ((("--rollback", "1.0.0"), "pvebakery 1.0.0 isn't in"),
                          (("--rollback", "0.2.9"), "pvebakery 0.2.9 is older than 0.3.0"),
                          (("--rollback", "1.2.0", "--with-op"), "--with-op doesn't go with --rollback")):
            rc, out = self.main("--all-nodes", *args)
            self.assertEqual(rc, 1, out)
            self.assertIn(why, out)
            self.assertNotIn("node2", out, "refused before any node is probed")


    # --uninstall (install.sh --uninstall): each other node's own install.sh --uninstall --this-node

    def test_uninstall_runs_each_nodes_own_install_sh(self):
        rc, out = self.main("--all-nodes")
        self.assertEqual((rc, self.installed()), (0, "1.2.3"), out)
        rc, out = self.main("--uninstall")
        self.assertEqual((rc, self.installed()), (0, "1.2.3"), out)
        self.assertIn("not uninstalled from node2 (no terminal to ask, and no --all-nodes)", out)
        rc, out = self.main("--uninstall", "--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"node2\s+1\.2\.3\s+uninstall")
        self.assertRegex(out, r"node3\s+offline\s+skipped: once it's back, \S+/current/install\.sh --uninstall "
                              r"--this-node, run on it")
        self.assertRegex(out, r"node4\s+unreachable\s+skipped")
        self.assertIn("== node2: uninstalling pvebakery", out)
        self.assertIn("node2: install.sh: removed: ", out, "its install.sh's own lines")
        self.assertIn("pvebakery uninstalled from node2", out)
        self.assertFalse(os.path.lexists(self.lib), "that node's install.sh removed it")
        rc, out = self.main("--uninstall", "--all-nodes")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"node2\s+not installed\s+nothing to remove")

    def test_uninstall_on_a_release_without_it_is_named(self):
        os.makedirs(os.path.join(self.lib, "1.0.0"))
        with open(os.path.join(self.lib, "1.0.0", "VERSION"), "w", encoding="utf-8") as f:
            f.write("1.0.0\n")
        with open(os.path.join(self.lib, "1.0.0", "install.sh"), "w", encoding="utf-8") as f:
            f.write('echo "install.sh: usage: install.sh [--all-nodes | --this-node] [--with-op]" >&2; exit 1\n')
        os.symlink("1.0.0", os.path.join(self.lib, "current"))
        rc, out = self.main("--uninstall", "--all-nodes")
        self.assertEqual(rc, 1, out)
        self.assertIn("node2: its release's install.sh has no --uninstall: remove it there by hand", out)
        self.assertIn("FAILED on node2", out)
        self.assertEqual(self.installed(), "1.0.0")

    def test_uninstall_goes_with_neither_with_op_nor_rollback(self):
        for opt in (("--with-op",), ("--rollback", "1.2.0")):
            rc, out = self.main("--uninstall", "--all-nodes", *opt)
            self.assertEqual(rc, 2, out)
            self.assertIn("--uninstall goes with neither --with-op nor --rollback", out)
            self.assertNotIn("node2", out, "refused before any node is probed")


if __name__ == "__main__":
    unittest.main()
