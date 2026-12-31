"""Parts of a launch template's guest: the modes its secrets' directories get (Instance.write_file), a container's data
volume marker (CtGuest.mount_data), and the health check in two parts, `baked` (the build's test stage runs it too:
baked_checks) and `command` (only a launch makes it true; a launch or refresh runs both: health_command)."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import LOCAL, pk


class Healthy(unittest.TestCase):
    """Guest.healthy: with healthCheck.logPassing, a passing try's last stderr line is logged, so a check can pass and
    still be read; without it, nothing is."""

    def check(self, *answers, log_passing=True):
        lines = []
        g = mock.Mock(lt={"healthCheck": {"command": "true", "logPassing": log_passing}},
                      log=mock.Mock(line=lines.append))
        g.name = "app-9001"
        g.exec = mock.Mock(side_effect=list(answers))
        bakery.patch(self, "HEALTH_WAIT", 0)
        return pk.Guest.healthy(g, "true"), lines

    def test_a_pass_that_says_something_is_logged(self):
        ok, lines = self.check((1, "", "not yet\n"), (0, "out\n", "first\nthe API didn't answer\n"))
        self.assertTrue(ok)
        self.assertEqual(lines, ["app-9001: health check passed, and said: the API didn't answer"])

    def test_a_pass_is_logged_only_when_the_template_opts_in(self):
        for log_passing in (False, None, "yes"):
            ok, lines = self.check((0, "", "Authorization: Bearer x\n"), log_passing=log_passing)
            self.assertEqual((ok, lines), (True, []), log_passing)

    def test_a_quiet_pass_logs_nothing(self):
        ok, lines = self.check((0, "all good\n", ""))
        self.assertEqual((ok, lines), (True, []), "stdout isn't logged")


class MountData(unittest.TestCase):
    """.pvebakery-created on a data volume a service owns: written and read by the container's root, never through a
    link or FIFO planted there. Runs mount_data's script with mountpoint stubbed (GNU dd: Linux only, as the suites
    run)."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.mp = os.path.join(self.d, "mp")
        os.mkdir(self.mp)

    def run_it(self):
        g = mock.Mock(lt={"dataVolume": {"mountPoint": self.mp}})
        g.name = "t"

        def ex(script, timeout):
            p = subprocess.run(["sh", "-c", script.replace("mountpoint -q", "true")], capture_output=True, text=True,
                               timeout=timeout)
            return p.returncode, p.stdout, p.stderr
        g.exec = ex
        pk.CtGuest.mount_data(g)

    def test_written_once(self):
        f = os.path.join(self.mp, ".pvebakery-created")
        self.run_it()
        with open(f, encoding="utf-8") as fh:
            first = fh.read()
        self.run_it()
        with open(f, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), first)

    def test_a_planted_link_is_never_followed(self):
        target = os.path.join(self.d, "elsewhere")
        os.symlink(target, os.path.join(self.mp, ".pvebakery-created"))   # dangling: a write would create it
        with self.assertRaises(pk.BuildFailed):
            self.run_it()
        self.assertFalse(os.path.exists(target))
        with open(target, "w", encoding="utf-8") as f:
            f.write("secret\n")   # now it exists: a read through the link would print it
        with self.assertRaises(pk.BuildFailed) as e:
            self.run_it()
        self.assertNotIn("secret", str(e.exception.detail))

    def test_a_fifo_doesnt_hang_it(self):
        os.mkfifo(os.path.join(self.mp, ".pvebakery-created"))   # nonblock: no writer reads as empty, at once
        self.run_it()
        self.assertTrue(stat.S_ISFIFO(os.lstat(os.path.join(self.mp, ".pvebakery-created")).st_mode), "not replaced")


class VmDataLabel(unittest.TestCase):
    """A VM's data volume is mounted by its label (naming.data_label). One made under another label (the name changed
    since) isn't mounted, and the refresh fails saying which label it has and what to do. Runs mount_data's script with
    blkid, mount and mountpoint stubbed and the fstab a temporary file."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.bin = os.path.join(self.d, "bin")
        os.mkdir(self.bin)
        for name, body in (("blkid", 'case "$1" in -p) exit 0 ;; *) echo "$LABEL_NOW" ;; esac'),
                           ("mount", "exit 0"), ("mountpoint", "exit 1")):
            with open(os.path.join(self.bin, name), "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\n{body}\n")
            os.chmod(os.path.join(self.bin, name), 0o755)

    def fails_with(self, label_now):
        g = mock.Mock(lt={"dataVolume": {"mountPoint": os.path.join(self.d, "mp")}})
        g.name = "t"
        fstab = os.path.join(self.d, "fstab")

        def ex(script, timeout, step):
            env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], LABEL_NOW=label_now)
            p = subprocess.run(["sh", "-c", script.replace("/etc/fstab", fstab)], capture_output=True, text=True,
                               timeout=timeout, env=env)
            return p.returncode, p.stdout, p.stderr
        g.exec = ex
        with self.assertRaises(pk.BuildFailed) as e:
            pk.Guest.mount_data(g)
        return str(e.exception.detail)

    def test_a_volume_made_under_another_label_says_so(self):
        msg = self.fails_with("old-data")
        self.assertIn("labelled 'old-data', not naming.data_label 'pvebakery-data'", msg)
        self.assertIn("e2label", msg)
        self.assertIn("change LABEL=old-data to LABEL=pvebakery-data in the running guest's", msg)

    def test_a_volume_with_the_label_that_isnt_mounted_says_that(self):
        self.assertIn("LABEL=pvebakery-data isn't mounted at", self.fails_with("pvebakery-data"))


class VmDataMarker(unittest.TestCase):
    """.pvebakery-created on a VM's data volume a service may own: a plain file or the launch fails, and root never
    writes or reads through what was planted there. Runs mount_data's script, blkid, mount and mountpoint stubbed."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.bin, self.mp = os.path.join(self.d, "bin"), os.path.join(self.d, "mp")
        self.marker = os.path.join(self.mp, ".pvebakery-created")
        os.mkdir(self.bin)
        os.mkdir(self.mp)
        for name in ("blkid", "mount", "mountpoint"):
            with open(os.path.join(self.bin, name), "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(self.bin, name), 0o755)

    def mount(self):
        """What mount_data logged."""
        g = mock.Mock(lt={"dataVolume": {"mountPoint": self.mp}})
        g.name = "t"

        def ex(script, timeout, step):
            env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"])
            p = subprocess.run(["sh", "-c", script.replace("/etc/fstab", os.path.join(self.d, "fstab"))],
                               capture_output=True, text=True, timeout=10, env=env)
            return p.returncode, p.stdout, p.stderr
        g.exec = ex
        pk.Guest.mount_data(g)
        return g.log.line.call_args[0][0]

    def refused(self):
        with self.assertRaises(pk.BuildFailed) as e:
            self.mount()
        self.assertIn("isn't a plain file", str(e.exception.detail))
        return str(e.exception.detail)

    def test_written_once_then_read(self):
        first = self.mount()
        self.assertRegex(first, r"\(created [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z\)")
        with open(self.marker, "w", encoding="utf-8") as f:
            f.write("2026-01-02T03:04:05Z\n")
        self.assertIn("(created 2026-01-02T03:04:05Z)", self.mount())

    FORGED = "2026-01-02T03:04:05Z\npvebakery: hello: refreshed"

    def test_a_marker_the_guest_rewrote_never_reaches_the_log(self):
        """https://github.com/sethkor/pvebakery/issues/315: a service that owns the volume can put a log line of its
        own in there."""
        for text in (self.FORGED, "\x1b[2J", "yesterday", ""):
            with self.subTest(text):
                with open(self.marker, "w", encoding="utf-8") as f:
                    f.write(text)
                said = self.mount()
                self.assertTrue(said.endswith("(created: its marker doesn't say)"), repr(said))

    def test_a_containers_marker_neither(self):
        g = mock.Mock(lt={"dataVolume": {"mountPoint": "/srv/data"}})
        g.name = "t"
        for text, want in ((self.FORGED, "(created: its marker doesn't say)"),
                           ("2026-01-02T03:04:05Z\n", "(created 2026-01-02T03:04:05Z)")):
            g.exec = lambda script, timeout, text=text: (0, text, "")
            pk.CtGuest.mount_data(g)
            self.assertEqual(g.log.line.call_args[0][0], f"t: data volume at /srv/data {want}")

    def test_a_dangling_link_isnt_written_through(self):
        target = os.path.join(self.d, "target")
        os.symlink(target, self.marker)
        self.refused()
        self.assertFalse(os.path.lexists(target))

    def test_a_link_to_a_file_isnt_read(self):
        target = os.path.join(self.d, "target")
        with open(target, "w", encoding="utf-8") as f:
            f.write("private\n")
        os.symlink(target, self.marker)
        self.assertNotIn("private", self.refused())

    def test_a_fifo_fails_at_once(self):
        os.mkfifo(self.marker)
        self.refused()


class SecretModes(unittest.TestCase):
    """A launch's first secret makes guest.config_dir 0755 and its secrets directory 0700, whatever the umask the
    guest's agent runs with (077 here), so a template's `files` under guest.config_dir (0644) can be read by a
    service that isn't root. Runs Instance.write_file's command (a VM's, through the agent) and a container's for real
    in a temporary tree."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = os.path.join(self.d, "etc", "pvebakery")

    @staticmethod
    def under_umask_077(argv, content):
        return subprocess.run(["sh", "-c", 'umask 077; exec "$@"', "sh", *argv], input=content, capture_output=True,
                              text=True, timeout=30)

    def vm_write(self, path, content, public=False):
        g = mock.Mock(node=LOCAL, vmid=9001)   # this node: qm guest exec here, not over SSH

        def agent_stdin(argv, data, timeout):
            p = self.under_umask_077(argv[argv.index("--") + 1:], data)
            self.assertEqual(p.returncode, 0, p.stderr)
            return '{"exitcode": 0}'
        g.agent_stdin = agent_stdin
        pk.Instance.write_file(g, path, content, public=public)

    def mode(self, *rel):
        return oct(os.stat(os.path.join(self.cfg, *rel)).st_mode & 0o777)

    def test_a_vms_first_secret_leaves_config_dir_readable(self):
        self.vm_write(os.path.join(self.cfg, "secrets", "token"), "s3cr3t\n")
        self.vm_write(os.path.join(self.cfg, "role"), "web\n", public=True)
        self.assertEqual((self.mode(), self.mode("secrets"), self.mode("secrets", "token"), self.mode("role")),
                         ("0o755", "0o700", "0o600", "0o644"))
        with open(os.path.join(self.cfg, "secrets", "token"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "s3cr3t\n")

    def test_existing_directories_keep_their_modes(self):
        os.makedirs(os.path.join(self.cfg, "secrets"))
        os.chmod(self.cfg, 0o750)
        os.chmod(os.path.join(self.cfg, "secrets"), 0o711)
        self.vm_write(os.path.join(self.cfg, "secrets", "token"), "s3cr3t\n")
        self.assertEqual((self.mode(), self.mode("secrets"), self.mode("secrets", "token")),
                         ("0o750", "0o711", "0o600"))

    def test_a_test_containers_secret_too(self):
        """Container.write_file (a container test instance's testSecrets, through pct exec): its command run for
        real, as the container would, under umask 077."""
        g = mock.Mock(vmid=9001)

        def run(argv, timeout, input):
            p = self.under_umask_077(argv[argv.index("--") + 1:], input)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p
        g.run = run
        pk.Container.write_file(g, os.path.join(self.cfg, "secrets", "token"), "s3cr3t\n")
        self.assertEqual((self.mode(), self.mode("secrets"), self.mode("secrets", "token")),
                         ("0o755", "0o700", "0o600"))


class HealthCheckParts(unittest.TestCase):
    """A launch template's healthCheck in two parts, `baked` (the build's test stage runs it too) and `command` (only
    a launch makes it true); a launch or refresh runs both."""

    class Inst:
        def __init__(self, fail=()):
            self.scripts, self.fail = [], fail

        def exec(self, script, timeout, step="exec"):
            self.scripts.append((step, script))
            return (1, "", "boom") if any(x in script for x in self.fail) else (0, "", "")

    class Log:
        def __init__(self):
            self.lines = []

        def line(self, text):
            self.lines.append(text)

        def step(self, name, out, err):
            pass

    def run_both(self, baked, command):
        cmd = pk.health_command({"healthCheck": {"baked": baked, "command": command}})
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False).returncode

    def test_a_launch_runs_both_parts_and_needs_both(self):
        self.assertEqual(self.run_both("true", "true"), 0)
        self.assertNotEqual(self.run_both("false", "true"), 0, "the baked part counts at a launch too")
        self.assertNotEqual(self.run_both("true", "false"), 0)
        self.assertNotEqual(self.run_both("true && false", "true"), 0, "each part a unit, not spliced")
        self.assertEqual(self.run_both("true # a comment", "true"), 0, "a part ending in a comment still ends")
        for one in ({"command": "test -s /x"}, {"baked": "test -s /x"}):
            self.assertEqual(pk.health_command({"healthCheck": one}), "test -s /x", "one part runs as written")

    def test_every_host_key_template_proves_its_host_key_at_build(self):
        """A container with a hostKey checks its host key in the baked part: the launch still runs it (in
        health_command), and the test stage does too."""
        tree = bakery.tree()
        with_key = [name for name, lt in tree["launch-templates"].items() if lt.get("hostKey")]
        self.assertTrue(with_key, "the fixture tree has a template with a hostKey")
        for name in with_key:
            lt = tree["launch-templates"][name]
            self.assertIn("/etc/ssh/ssh_host_ed25519_key", lt["healthCheck"]["baked"], name)
            self.assertIn(lt["healthCheck"]["baked"], pk.health_command(lt), name)

    def test_the_test_stage_runs_its_recipes_baked_checks(self):
        tree = {"launch-templates": {
            "b": {"name": "b", "recipe": "r", "hostKey": "b-key", "healthCheck": {"baked": "check-b"}},
            "a": {"name": "a", "recipe": "r", "healthCheck": {"baked": "check-a", "command": "launch-only"}},
            "c": {"name": "c", "recipe": "r", "healthCheck": {"command": "no-baked-part"}},
            "o": {"name": "o", "recipe": "other", "healthCheck": {"baked": "check-o"}},
            "t": {"name": "t", "recipe": "r", "refresh": "template"}}}
        inst, log = self.Inst(), self.Log()
        pk.baked_checks(tree, "r", inst, log)
        steps = [st for st, _ in inst.scripts]
        self.assertEqual(steps, ["test-a-baked", "test-b-host-key", "test-b-baked"],
                         "the one without a hostKey first, before any drop-in; never another recipe's or a command")
        self.assertEqual([sc for _, sc in inst.scripts][0::2], ["check-a", "check-b"])
        self.assertNotIn("launch-only", "".join(sc for _, sc in inst.scripts))
        self.assertIn("test: launch template b's baked health check passed", log.lines)
        pk.baked_checks(tree, "none", inst, log)
        self.assertEqual(len(inst.scripts), 3, "a recipe no launch template uses: nothing to run")

    def test_the_test_stage_makes_a_key_of_each_type_and_checks_sshd_loads_it(self):
        def lt(name, hk):
            return {"name": name, "recipe": "r", "hostKey": hk, "healthCheck": {"baked": "check-" + name}}
        two = [{"name": "k1", "type": "ed25519"}, {"name": "k2", "type": "ecdsa-p384"}]
        tree = {"launch-templates": {"a": lt("a", [two[1]]), "b": lt("b", "b-key"), "c": lt("c", two)}}
        inst = self.Inst()
        pk.baked_checks(tree, "r", inst, self.Log())
        a, b, c = [sc for st, sc in inst.scripts if st.endswith("-host-key")]
        self.assertIn("printf %s 'HostKey /etc/ssh/ssh_host_ecdsa_key\n'", a)
        self.assertIn(" ssh_host_ed25519_key ssh_host_ed25519_key.pub", a, "no other key left")
        self.assertNotIn(" ssh_host_ecdsa_key ", a.split("rm -f ", 1)[1].split("\n", 1)[0])
        self.assertIn("rm -f ssh_host_ecdsa_key ssh_host_ecdsa_key.pub\nssh-keygen -q -t ecdsa -b 384 -N '' "
                      "-f ssh_host_ecdsa_key\n", a, "Proxmox's own is P-256")
        self.assertIn("sshd -T", a)
        self.assertIn("[ -s ssh_host_ed25519_key ] || {", b, "a's layout may have removed it")
        self.assertNotIn("sshd -T", b, "one default key: as before")
        self.assertIn("printf %s 'HostKey /etc/ssh/ssh_host_ed25519_key\nHostKey /etc/ssh/ssh_host_ecdsa_key\n'", c)
        for sc in (a, b, c):
            subprocess.run(["sh", "-n", "-c", sc], check=True)

        pool = {"launch-templates": {"p": {"name": "p", "recipe": "r", "refresh": "warm-pool",
                                           "healthCheck": {"baked": "check-p"}, "hostKeyType": "ecdsa-p384"}}}
        inst = self.Inst()
        pk.baked_checks(pool, "r", inst, self.Log())
        self.assertEqual([st for st, _ in inst.scripts], ["test-p-host-key", "test-p-baked"])
        self.assertIn("ssh-keygen -q -t ecdsa -b 384", inst.scripts[0][1], "tried before a refresh takes a worker out")
        self.assertNotIn("HostKey /etc/ssh", inst.scripts[0][1], "a worker gets no drop-in")
        lts = pool["launch-templates"]
        lts["z"] = {"name": "z", "recipe": "r", "refresh": "two-slots", "healthCheck": {"baked": "check-z"}}
        self.assertEqual([lt["name"] for lt in pk.baked_templates(pool, "r")], ["z", "p"],
                         "z sees the image's own keys")
        del lts["z"]
        typed = pk.baked_inputs(pool, "r")
        pool["launch-templates"]["p"]["hostKeyType"] = "ed25519"
        self.assertNotEqual(typed, pk.baked_inputs(pool, "r"))
        inst = self.Inst()
        pk.baked_checks(pool, "r", inst, self.Log())
        self.assertEqual([st for st, _ in inst.scripts], ["test-p-baked"], "the default: as before")

        with self.assertRaises(pk.BuildFailed) as e:
            pk.baked_checks(tree, "r", self.Inst(fail=("sshd -T",)), self.Log())
        self.assertEqual((e.exception.stage, e.exception.step), ("test", "a host key layout"))

    def test_a_key_type_is_an_input_of_the_build_only_when_it_isnt_the_default(self):
        def h(hk):
            return pk.baked_inputs({"launch-templates": {"a": {"name": "a", "recipe": "r", "hostKey": hk,
                                                               "healthCheck": {"baked": "x"}}}}, "r")
        self.assertEqual(h("k"), hashlib.sha256(json.dumps([["a", "x", True]]).encode()).hexdigest()[:16],
                         "as before there were types")
        self.assertEqual(h("k"), h([{"name": "k", "type": "ed25519"}]))
        self.assertNotEqual(h("k"), h([{"name": "k", "type": "ecdsa-p384"}]))

    def test_a_failing_baked_check_fails_the_test_stage(self):
        tree = {"launch-templates": {"a": {"name": "a", "recipe": "r", "healthCheck": {"baked": "check-a"}}}}
        with self.assertRaises(pk.BuildFailed) as e:
            pk.baked_checks(tree, "r", self.Inst(fail=("check-a",)), self.Log())
        self.assertEqual((e.exception.stage, e.exception.step), ("test", "a baked health check"))
        self.assertIn("`check-a`: exit 1", e.exception.detail)
        self.assertIn("boom", e.exception.detail)


if __name__ == "__main__":
    unittest.main()
