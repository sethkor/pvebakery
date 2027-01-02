"""`pvebakery check`'s schema: every rule check_all holds a tree to, one broken file at a time in a copy of the fixture
tree (bakery.TreeCase); infrastructure's preferredNode; a component version's own files (components/<name>/<x.y.z>/),
packed the same way every time."""
import base64
import builtins
import copy
import errno
import io
import os
import shutil
import subprocess
import sys
import tarfile
from unittest import mock

import bakery
import yaml
from bakery import pk


class Check(bakery.TreeCase):
    def test_repo_files_pass(self):
        t = pk.check_all(bakery.TREE)
        self.assertIn("hello", t["pipelines"])

    def test_health_check_parts(self):
        """baked and/or command, each a shell command, and logPassing true or false; nothing else."""
        lt = "launch-templates/hello-same.yml"
        for bad, msg in (({}, "and/or command"), ({"baked": ""}, "and/or command"), ({"command": 1}, "and/or command"),
                         ({"baked": "true", "test": "true"}, "unknown key test"),
                         ({"logPassing": True}, "and/or command"),
                         ({"baked": "true", "logPassing": "yes"}, "logPassing: true or false")):
            self.setUp()
            self.edit(lt, lambda d, b=bad: d.update(healthCheck=b))
            self.fails(msg)
        for good in ({"baked": "true"}, {"command": "true"}, {"baked": "true", "command": "true"},
                     {"command": "true", "logPassing": False}, {"baked": "true", "logPassing": True}):
            self.setUp()
            self.edit(lt, lambda d, g=good: d.update(healthCheck=g))
            pk.check_all(self.root)

    def test_nothing_names_local(self):
        # The fixture tree passes (test_repo_files_pass). A file in the tree's directories naming `local` fails.
        for text in ("STORAGE = \"local\"\n", "  vm: local:import\n", "storage: local\n",
                     "cp x /var/lib/vz/import/\n", "x  # ok\ncp y /var/lib/vz/template/cache/\n"):
            with open(os.path.join(self.root, "launch-hooks", "extra.sh"), "w", encoding="utf-8") as f:
                f.write(text)
            self.fails("names `local` as a storage or /var/lib/vz")
        # Comments, Markdown, and files outside the tree's definition directories may
        with open(os.path.join(self.root, "launch-hooks", "extra.sh"), "w", encoding="utf-8") as f:
            f.write("# never on local:import or /var/lib/vz\nif node == local:\n")
        with open(os.path.join(self.root, "launch-hooks", "README.md"), "w", encoding="utf-8") as f:
            f.write("not on local:import\n")
        with open(os.path.join(self.root, "on-node.sh"), "w", encoding="utf-8") as f:
            f.write("cp x /var/lib/vz/import/\n")
        pk.check_all(self.root)

    def test_an_ubuntu_oval_vm_needs_2048_mib_and_a_container_is_warned(self):
        """A VM pipeline whose parent's CVE scanner is ubuntu-oval refuses infrastructure under 2048 MiB: oscap was
        killed out of memory in a 1024 MiB VM, taking the guest agent with it. A container pipeline on the same
        parent passes, with a warning from `check` (its scan passed in a 1024 MiB container). A Debian parent's
        debsecan has no minimum: hello-files is on preferred's 1024 MiB in the fixture tree, which passes quietly."""
        self.assertEqual(pk.SCANNERS["ubuntu-oval"].memory, 2048)
        t = pk.check_all(self.root)
        self.assertEqual(t["infrastructure"]["preferred"]["memoryMiB"], 1024)
        self.assertEqual(pk.memory_warnings(t), [])
        self.edit("pipelines/hello-ubuntu.yml", lambda d: d.update(infrastructure="preferred"))
        self.fails("pipelines/hello-ubuntu.yml: infrastructure/preferred.yml's memoryMiB 1024 is under 2048, the "
                   "least for parent ubuntu-24.04-server-cloudimg")
        self.edit("infrastructure/preferred.yml", lambda d: d.update(memoryMiB=2048))
        self.assertEqual(pk.memory_warnings(pk.check_all(self.root)), [])
        self.setUp()
        self.edit("pipelines/hello-ct-ubuntu.yml", lambda d: d.update(infrastructure="preferred"))
        warned = pk.memory_warnings(pk.check_all(self.root))
        self.assertEqual(len(warned), 1, warned)
        self.assertTrue(warned[0].startswith("pipelines/hello-ct-ubuntu.yml: infrastructure/preferred.yml's "
                                             "memoryMiB 1024 is under 2048, the least for parent "
                                             "ubuntu-24.04-standard"), warned)
        self.assertIn("its CVEs are recorded as unknown", warned[0])
        env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
        p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "--root", self.root,
                            "check"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertIn(f"warning: {warned[0]}\n", p.stderr, "`check` passes and says so")

    def test_a_window_no_scheduled_run_starts_in_is_a_warning(self):
        env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
        for window, warned in (("12:00-13:00", True), ("02:00-05:00", False)):
            with self.subTest(window):
                self.edit("launch-templates/hello-same.yml",
                          lambda d, w=window: d.update(refreshWindow=w, enabled=True))
                p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "--root",
                                    self.root, "check"], capture_output=True, text=True, env=env, timeout=120)
                self.assertEqual(0, p.returncode, p.stderr)
                self.assertEqual(warned, "warning: launch-templates/hello-same.yml: refreshWindow 12:00-13:00: no "
                                         "scheduled run starts in it" in p.stderr, p.stderr)

    def test_which_windows_the_scheduled_runs_miss(self):
        """02:15 and 03:00, each up to 5 minutes late, and the refresh a few minutes after."""
        def warned(window, enabled=True):
            lt = {"enabled": enabled, **({"refreshWindow": window} if window else {})}
            return bool(pk.window_warnings({"launch-templates": {"x": lt}}))
        for window in ("03:00-04:00", "02:00-03:00", "02:20-02:40", "22:30-02:16", "23:00-22:00", None):
            self.assertFalse(warned(window), window)
        for window in ("22:30-01:30", "02:26-03:00", "03:11-04:00", "01:00-02:15", "12:00-13:00"):
            self.assertTrue(warned(window), window)
        self.assertFalse(warned("12:00-13:00", enabled=False), "no scheduled run refreshes a disabled one anyway")

    def test_component_refuses_actions_outside_the_subset(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0]["steps"][0].update(action="S3Download"))
        self.fails("action 'S3Download' not supported")

    def test_component_phase_names_and_order(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0].update(name="install"))
        self.fails("phase must be one of build, validate, test")

    def bash_step(self, d):
        """hello's first ExecuteBash step (its build phase's Enable)."""
        return next(st for st in d["phases"][0]["steps"] if st["action"] == "ExecuteBash")

    def test_a_vm_recipes_steps_are_ascii(self):
        """The guest agent takes ASCII only (Instance.exec): check refuses a VM recipe's step that isn't, with its
        parameters filled in, before any instance exists; the commands' line as the build's ERR trap counts it."""
        comp = "components/hello/1.0.0.yml"
        self.edit(comp, lambda d: self.bash_step(d)["inputs"]["commands"].append("echo done \u2026"))
        with self.assertRaisesRegex(pk.Invalid, r"recipes/hello/1\.0\.0\.yml: component hello/1\.0\.0: phase build: "
                                                r"step \w+: non-ASCII character U\+2026 on line \d+ of its commands"):
            pk.check_all(self.root)
        # A recipe's value filled into a file action's content
        self.setUp()
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(greeting="h\u00e9llo"))
        self.fails("step Page: non-ASCII character U+00E9 on line 1 of content of its CreateFile entry 1")
        # A default filled in, and a path
        self.setUp()
        self.edit(comp, lambda d: d["parameters"][1]["port"].update(default="80\u2009"))
        self.fails("U+2009 on line 6 of content of its CreateFile entry 1")
        self.setUp()
        self.edit(comp, lambda d: d["phases"][0]["steps"][0]["inputs"][0].update(path="/var/www/h\u00e9llo"))
        self.fails("step PageDirectory: non-ASCII character U+00E9 on line 1 of path of its CreateFolder entry 1")
        # A key step_script never writes into the script doesn't reach the guest
        self.setUp()
        self.edit(comp, lambda d: d["phases"][0]["steps"][0]["inputs"][0].update(note="caf\u00e9"))
        pk.check_all(self.root)
        # An unpinned resolve: replaces the default at build time, so the default isn't checked in its place
        self.setUp()
        self.edit(comp, lambda d: d["parameters"][0]["greeting"].update(default="h\u00e9llo"))
        self.edit("recipes/hello-files/1.0.0.yml",   # the one other recipe that leaves greeting to its default
                  lambda d: d["components"][0].update(parameters={"greeting": "hi"}))
        self.edit("recipes/hello/1.0.0.yml",
                  lambda d: d["components"][0]["parameters"].update(greeting={"resolve": "github-runner"}))
        pk.check_all(self.root)

    def test_a_container_recipes_steps_may_be_any_text(self):
        # pct exec takes any bytes on stdin
        self.edit("components/hello-ct/1.0.0.yml",
                  lambda d: d["phases"][0]["steps"][0]["inputs"]["commands"].append("echo done \u2026"))
        pk.check_all(self.root)
        # A VM component's parameter that no step uses is never filled in
        self.setUp()
        self.edit("components/hello/1.0.0.yml",
                  lambda d: d["parameters"].append({"unused": {"type": "string", "default": "\u2026"}}))
        pk.check_all(self.root)

    def test_a_vm_launch_templates_commands_are_ascii(self):
        for rel, edit, msg in (
                ("launch-templates/hello-same.yml", lambda d: d["healthCheck"].update(baked="true \u2014 x"),
                 "hello-same.yml: healthCheck baked: non-ASCII character U+2014 on line 1"),
                ("launch-templates/hello-same.yml", lambda d: d["healthCheck"].update(command="true\n\u00e9"),
                 "healthCheck command: non-ASCII character U+00E9 on line 2"),
                ("launch-templates/hello-dispatcher.yml", lambda d: d.update(launchCommand="echo \u2026"),
                 "hello-dispatcher.yml: launchCommand: non-ASCII character U+2026"),
                ("launch-templates/hello-dispatcher.yml", lambda d: d["handoverCheck"].update(command="echo \u2026"),
                 "hello-dispatcher.yml: handoverCheck command: non-ASCII character U+2026"),
                ("launch-templates/hello-pool.yml", lambda d: d.update(launchCommand="echo \u2026"),
                 "hello-pool.yml: launchCommand: non-ASCII character U+2026"),
                ("launch-templates/hello-pool.yml", lambda d: d["healthCheck"].update(baked="echo \u2026"),
                 "hello-pool.yml: healthCheck baked: non-ASCII character U+2026")):
            with self.subTest(msg):
                self.setUp()
                self.edit(rel, edit)
                self.fails(msg)
        # A container's run through pct exec: any text
        self.setUp()
        self.edit("launch-templates/hello-ct.yml",
                  lambda d: d.update(launchCommand="echo \u2026", healthCheck={"baked": "true \u2014 x"}))
        pk.check_all(self.root)

    def test_component_undeclared_placeholder(self):
        self.edit("components/hello/1.0.0.yml",
                  lambda d: self.bash_step(d)["inputs"]["commands"].append("echo {{ nope }}"))
        self.fails("{{ nope }} is not a declared parameter")

    def test_component_unknown_key_is_a_typo(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0]["steps"][0].update(timeoutSecs=5))
        self.fails("unknown key timeoutSecs")

    def test_file_name_is_the_version(self):
        os.rename(os.path.join(self.root, "components/hello/1.0.0.yml"),
                  os.path.join(self.root, "components/hello/1.0.yml"))
        self.fails("file name must be <x.y.z>.yml")

    def test_step_names_have_no_spaces(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0]["steps"][0].update(name="Write it"))
        self.fails("step names: letters, digits, _ and - (no spaces)")

    def test_execute_bash_inputs(self):
        self.edit("components/hello/1.0.0.yml", lambda d: self.bash_step(d).update(inputs={"command": ["true"]}))
        self.fails("missing commands")
        self.edit("components/hello/1.0.0.yml", lambda d: self.bash_step(d).update(inputs={"commands": "true"}))
        self.fails("ExecuteBash commands: a non-empty list of strings")

    def test_file_action_inputs_need_a_path(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0]["steps"][0].update(
            action="CreateFolder", inputs=[{"permissions": "0755"}]))
        self.fails("CreateFolder inputs: each entry has an absolute path")

    def test_set_file_permissions_needs_permissions(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d["phases"][0]["steps"][0].update(
            action="SetFilePermissions", inputs=[{"path": "/etc/x"}]))
        self.fails("SetFilePermissions inputs: each entry has permissions")

    def test_name_matches_directory(self):
        self.edit("components/hello/1.0.0.yml", lambda d: d.update(name="bye"))
        self.fails("name must be 'hello'")

    def test_recipe_needs_an_existing_component_version(self):
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0].update(version="1.9.0"))
        self.fails("no such component version")

    def test_recipe_parameter_must_be_declared(self):
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(colour="red"))
        self.fails("parameter colour is not declared")

    def test_recipe_baseline_skip_names_files_under_the_config_dir_only(self):
        """baselineSkip: what a launch or the guest's own service writes after the build, left out of the baseline.
        An allow-list: only under guest.config_dir (the site's own directory, which no package may own, matched
        literally), wildcards in the file name and in the directories below it, never a directory below it named like
        a directory of code."""
        c = pk.GUEST_CONFIG_DIR
        ok = [f"{c}/app/*", f"{c}/app/state/*.json", f"{c}/app/run/pid?", f"{c}/token", f"{c}/app/library/x",
              f"{c}/app/*/*", f"{c}/a*/x", f"{c}/*/state/*", f"{c}/app/keys/?*/*.pub", f"{c}/app/*/*/*.py",
              f"{c}/app/*/.env"]
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(baselineSkip=ok))
        self.assertEqual(ok, pk.check_all(self.root)["recipes"]["hello"]["1.0.0"]["baselineSkip"])
        for bad, msg in ((f"{c[1:]}/app/*", "an absolute path"),
                         (f"{c}/.hidden/x", "an absolute path"),
                         (f"{c}/app/.*/x", "an absolute path"),          # a wildcard directory starting with .
                         (f"{c}/app/*/../x", "an absolute path"),
                         ("/etc/*/app/x", "not under guest.config_dir"),   # wildcards only below config_dir
                         (f"{c}*/app/x", "not under guest.config_dir"),
                         (f"{c[:-1]}?/app/x", "not under guest.config_dir"),
                         (f"{c}/app/x y", "an absolute path"),          # a baseline's skips are space-separated
                         (f"{c}/app/..", "can't be . or .."),
                         ("/etc/app/*", "not under guest.config_dir"),  # any other /etc/<dir>: NEVER_SKIP can't be
                         ("/etc/kubernetes/manifests/*", "not under guest.config_dir"),   # complete
                         ("/etc/ssh/*", "not under guest.config_dir"),
                         ("/usr/bin/*", "not under guest.config_dir"),
                         ("/opt/app/run/*", "not under guest.config_dir"),
                         ("/etc/*", "not under guest.config_dir"),
                         (f"{c}x/y", "not under guest.config_dir"),     # a sibling that starts the same
                         (f"{c}/../ssh/x", "an absolute path"),
                         (f"{c}/app/bin/*", "bin is named like a directory of code"),
                         (f"{c}/app/x/lib64/y", "lib64 is named like a directory of code"),
                         (f"{c}/libexec/x", "libexec is named like a directory of code"),
                         (f"{c}/app/Bin/x", "Bin is named like a directory of code"),
                         (f"{c}/app/*/lib/*", "lib is named like a directory of code"),   # beside a wildcard too
                         (f"{c}/*/LibExec/*/x", "LibExec is named like a directory of code")):
            self.edit("recipes/hello/1.0.0.yml", lambda d, b=bad: d.update(baselineSkip=[b]))
            self.fails(msg)
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(baselineSkip=f"{c}/app/*"))
        self.fails("baselineSkip must be a list of path patterns")

    def test_recipe_keep_snapd_only_on_a_parent_with_snapd(self):
        """keepSnapd: true or false, and only where the parent's images ship snapd (the Ubuntu cloud image)."""
        self.edit("recipes/hello-ubuntu/1.0.1.yml", lambda d: d.update(keepSnapd=True))
        self.assertIs(pk.check_all(self.root)["recipes"]["hello-ubuntu"]["1.0.1"]["keepSnapd"], True)
        self.edit("recipes/hello-ubuntu/1.0.1.yml", lambda d: d.update(keepSnapd="yes"))
        self.fails("keepSnapd must be true or false")
        self.edit("recipes/hello-ubuntu/1.0.1.yml", lambda d: d.pop("keepSnapd"))
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(keepSnapd=False))
        self.fails("keepSnapd: parent debian-13-genericcloud has no snapd to keep")
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.pop("keepSnapd"))
        self.edit("recipes/hello-ct-ubuntu/1.0.0.yml", lambda d: d.update(keepSnapd=True))
        self.fails("keepSnapd: parent ubuntu-24.04-standard has no snapd to keep")   # Proxmox's template has none

    def test_recipe_keep_cockpit_only_on_an_el_vm_parent(self):
        """keepCockpit: true or false, and only on an AlmaLinux or Rocky Linux VM parent, the one seal that masks
        cockpit.socket (https://github.com/sethkor/pvebakery/issues/186); refused on any other VM parent and on every
        container parent, EL's included."""
        for r in ("hello-almalinux", "hello-rocky"):
            for keep in (True, False):
                self.edit(f"recipes/{r}/1.0.0.yml", lambda d, k=keep: d.update(keepCockpit=k))
                self.assertIs(pk.check_all(self.root)["recipes"][r]["1.0.0"]["keepCockpit"], keep, r)
            self.edit(f"recipes/{r}/1.0.0.yml", lambda d: d.pop("keepCockpit"))
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(keepCockpit="yes"))
        self.fails("keepCockpit must be true or false")
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.pop("keepCockpit"))
        for r, parent in (("hello", "debian-13-genericcloud"), ("hello-ubuntu", "ubuntu-24.04-server-cloudimg"),
                          ("hello-alpine", "alpine-3.25-cloudinit"), ("hello-ct-rocky", "rocky-10-standard"),
                          ("hello-ct-almalinux", "almalinux-10-standard")):
            with self.subTest(r):
                f = f"recipes/{r}/{'1.0.1' if r == 'hello-ubuntu' else '1.0.0'}.yml"
                self.edit(f, lambda d: d.update(keepCockpit=True))
                self.fails(f"keepCockpit: parent {parent} has no cockpit mask to skip")
                self.edit(f, lambda d: d.pop("keepCockpit"))

    def test_recipe_keep_kdump_only_on_an_el_vm_parent(self):
        """keepKdump: true or false, and only on an AlmaLinux or Rocky Linux VM parent, the one seal that masks kdump
        and removes crashkernel= (https://github.com/sethkor/pvebakery/issues/189); refused on any other VM parent
        and on every container parent, EL's included."""
        for r in ("hello-almalinux", "hello-rocky"):
            for keep in (True, False):
                self.edit(f"recipes/{r}/1.0.0.yml", lambda d, k=keep: d.update(keepKdump=k))
                self.assertIs(pk.check_all(self.root)["recipes"][r]["1.0.0"]["keepKdump"], keep, r)
            self.edit(f"recipes/{r}/1.0.0.yml", lambda d: d.pop("keepKdump"))
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(keepKdump="yes"))
        self.fails("keepKdump must be true or false")
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.pop("keepKdump"))
        for r, parent in (("hello", "debian-13-genericcloud"), ("hello-ubuntu", "ubuntu-24.04-server-cloudimg"),
                          ("hello-alpine", "alpine-3.25-cloudinit"), ("hello-ct-rocky", "rocky-10-standard"),
                          ("hello-ct-almalinux", "almalinux-10-standard")):
            with self.subTest(r):
                f = f"recipes/{r}/{'1.0.1' if r == 'hello-ubuntu' else '1.0.0'}.yml"
                self.edit(f, lambda d: d.update(keepKdump=True))
                self.fails(f"keepKdump: parent {parent} has no kdump mask to skip")
                self.edit(f, lambda d: d.pop("keepKdump"))

    def test_recipe_agent_permissive_only_on_an_el_vm_parent(self):
        """agentPermissive: true or false, and only on an AlmaLinux or Rocky Linux VM parent, whose agent EL_AGENT makes
        permissive; refused on any other VM parent and on every container parent, EL's included."""
        for r in ("hello-almalinux", "hello-rocky"):
            for value in (True, False):
                self.edit(f"recipes/{r}/1.0.0.yml", lambda d, v=value: d.update(agentPermissive=v))
                self.assertIs(pk.check_all(self.root)["recipes"][r]["1.0.0"]["agentPermissive"], value, r)
            self.edit(f"recipes/{r}/1.0.0.yml", lambda d: d.pop("agentPermissive"))
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(agentPermissive="no"))
        self.fails("agentPermissive must be true or false")
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.pop("agentPermissive"))
        for r, parent in (("hello", "debian-13-genericcloud"), ("hello-alpine", "alpine-3.25-cloudinit"),
                          ("hello-ct-rocky", "rocky-10-standard")):
            with self.subTest(r):
                self.edit(f"recipes/{r}/1.0.0.yml", lambda d: d.update(agentPermissive=False))
                self.fails(f"agentPermissive: parent {parent}'s agent isn't made permissive")
                self.edit(f"recipes/{r}/1.0.0.yml", lambda d: d.pop("agentPermissive"))

    def check_says(self):
        """What check_all says about the tree: "" when it passes, else its message."""
        try:
            pk.check_all(self.root)
        except pk.Invalid as e:
            return str(e)
        return ""

    def test_agent_permissive_false_only_with_a_template_launch_template(self):
        """A recipe with agentPermissive: false makes guests whose agent refuses guest-exec: refused with a launch
        template that starts guests (two slots, same identity, a warm pool), which runs its health check through it;
        a template launch template (never started) may use it, and true is accepted with any."""
        self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(agentPermissive=False))
        self.assertNotIn("agentPermissive", self.check_says(), "no launch template uses hello-rocky")
        refused = "recipe hello-rocky 1.0.0 sets agentPermissive: false, so its guests' agent refuses guest-exec"
        for lt in ("hello", "hello-same", "hello-pool"):
            with self.subTest(lt):
                p = os.path.join(self.root, "launch-templates", f"{lt}.yml")
                with open(p, encoding="utf-8") as f:
                    before = f.read()
                self.edit(f"launch-templates/{lt}.yml", lambda d: d.update(recipe="hello-rocky"))
                self.assertIn(refused, self.check_says())
                self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(agentPermissive=True))
                self.assertNotIn("agentPermissive", self.check_says())
                self.edit("recipes/hello-rocky/1.0.0.yml", lambda d: d.update(agentPermissive=False))
                with open(p, "w", encoding="utf-8") as f:
                    f.write(before)
        self.edit("launch-templates/runner-ephemeral.yml", lambda d: d.update(recipe="hello-rocky"))
        self.assertNotIn("agentPermissive", self.check_says(), "a template launch template may")

    def test_recipe_keep_auto_updates_is_a_boolean(self):
        """keepAutoUpdates: true or false, on any parent."""
        for r, v in (("hello", "1.0.0"), ("hello-ubuntu", "1.0.1"), ("hello-ct", "1.0.0"),
                     ("hello-ct-ubuntu", "1.0.0")):
            self.edit(f"recipes/{r}/{v}.yml", lambda d: d.update(keepAutoUpdates=True))
            self.assertIs(pk.check_all(self.root)["recipes"][r][v]["keepAutoUpdates"], True, r)
            self.edit(f"recipes/{r}/{v}.yml", lambda d: d.pop("keepAutoUpdates"))
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(keepAutoUpdates="no"))
        self.fails("keepAutoUpdates must be true or false")

    def test_recipe_parent_matches_kind(self):
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(parent="debian-13-standard"))
        self.fails("parent must be a vm parent")
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(parent="ubuntu-24.04-standard"))
        self.fails("parent must be a vm parent")

    def test_recipe_resolve_only_known_sources(self):
        self.edit("recipes/hello/1.0.0.yml",
                  lambda d: d["components"][0]["parameters"].update(greeting={"resolve": "latest"}))
        # tests/fixtures/pvebakery.yaml's
        self.fails("resolve: 'latest' isn't one of pvebakery.yaml's sources "
                   "(claude-code-stable, github-runner, labgate)")
        with mock.patch.object(pk, "RESOLVABLE", {}):
            self.fails("isn't one of pvebakery.yaml's sources (it declares none)")

    def test_recipe_pin_is_a_string_and_nothing_else_beside_resolve(self):
        """{resolve: <source>, pin: <version>} or {resolve: <source>, field: <field>}, nothing else."""
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
            greeting={"resolve": "github-runner", "pin": 2}))
        self.fails("pin must be a string")
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
            greeting={"resolve": "github-runner", "version": "2.338.2"}))
        self.fails("unknown key version")

    def test_recipe_field_is_one_the_source_has(self):
        """A github-release has a sha256 field, an apt source only its version; no pin with a field."""
        apt = {"example-apt": {"type": "apt", "index": "https://apt.example.org/Packages", "package": "hello"}}
        with mock.patch.object(pk, "RESOLVABLE", {**pk.RESOLVABLE, "example-apt": pk.SOURCE_TYPES["apt"][2]}), \
                mock.patch.object(pk, "SOURCES", {**pk.SOURCES, **apt}):
            self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
                greeting={"resolve": "example-apt", "field": "sha256"}))
            self.fails("field must be one of version for example-apt")
            self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
                greeting={"resolve": "example-apt"}))
            pk.check_all(self.root)
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
            greeting={"resolve": "github-runner", "field": "sha256", "pin": "2.338.2"}))
        self.fails("pin and field don't go together")
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0]["parameters"].update(
            greeting={"resolve": "github-runner", "field": "sha256"}))
        pk.check_all(self.root)

    def test_required_parameter_needs_a_value(self):
        def drop_default(d):
            del d["parameters"][0]["greeting"]["default"]
        self.edit("components/hello/1.0.0.yml", drop_default)
        self.edit("recipes/hello/1.0.0.yml", lambda d: d["components"][0].pop("parameters"))
        self.fails("parameter greeting has no default and no value")

    def test_pipeline_recipe_version_must_exist(self):
        self.edit("pipelines/hello.yml", lambda d: d.update(recipe="hello/2.0.0"))
        self.fails("recipe hello/2.0.0 doesn't exist")

    def test_a_build_instance_name_fits_a_vm_name(self):
        bakery.patch(self, "INSTANCE_PREFIX", "k" * 31)   # k…k-github-actions-runner-9999-build: 64 characters
        self.fails("pipelines/github-actions-runner.yml: its build instances' names")
        bakery.patch(self, "INSTANCE_PREFIX", "k" * 30)
        pk.check_all(self.root)

    def test_at_least_monthly(self):
        self.edit("pipelines/hello.yml", lambda d: d["schedule"].update(maxAgeDays=45))
        self.fails("maxAgeDays: 1 to 30")

    def test_data_volume_never_hides_system_files(self):
        for bad in ("/etc", "/etc/app", "/usr", "/usr/local/data", "/var", "/var/lib", "/var/log", "/proc/x", "/run/x",
                    "/boot", "/root", "/tmp", "/lib64", "/var/run", "/var/lock/x", "/var/lib/dpkg",
                    "/var/lib/systemd/x"):
            self.edit("launch-templates/hello-same.yml", lambda d, bad=bad: d["dataVolume"].update(mountPoint=bad))
            self.fails(f"dataVolume: mountPoint {bad} would hide the system's own files")
        for good in ("/srv/data", "/var/lib/app", "/opt/app", "/home/app", "/mnt/data", "/etcetera", "/usrdata"):
            self.edit("launch-templates/hello-same.yml", lambda d, good=good: d["dataVolume"].update(mountPoint=good))
            pk.check_all(self.root)

    def test_a_data_volumes_backup_is_a_containers_boolean(self):
        lt = "launch-templates/hello-ct.yml"
        for good in (True, False):
            self.edit(lt, lambda d, v=good: d["dataVolume"].update(backup=v))
            pk.check_all(self.root)
        for bad in (None, 1, 0, "yes", "true", []):
            with self.subTest(bad):
                self.edit(lt, lambda d, v=bad: d["dataVolume"].update(backup=v))
                self.fails("dataVolume: backup: true or false")
        self.edit(lt, lambda d: d["dataVolume"].pop("backup"))
        for v in (True, False):   # a VM's is in its backups already, so neither would mean anything
            self.edit("launch-templates/hello-same.yml", lambda d, v=v: d["dataVolume"].update(backup=v))
            self.fails("dataVolume: backup: an LXC launch template's")

    def test_lifecycle_keeps_the_previous_version(self):
        self.edit("distribution/every-node.yml", lambda d: d["lifecycle"].update(keep=1))
        self.fails("lifecycle keep ≥ 2")

    def test_lifecycle_recycle_days(self):
        self.edit("distribution/every-node.yml", lambda d: d["lifecycle"].update(recycleDays=0))
        pk.check_all(self.root)
        for bad in (-1, 366, True, "7"):
            self.edit("distribution/every-node.yml", lambda d, bad=bad: d["lifecycle"].update(recycleDays=bad))
            self.fails("lifecycle recycleDays: 0 to 365")

    def test_lifecycle_and_its_keep_are_optional(self):
        """No lifecycle, or one without keep: the default (5) applies; an unknown key under it still fails."""
        self.edit("distribution/every-node.yml", lambda d: d.pop("lifecycle"))
        self.edit("distribution/keep-two.yml", lambda d: d.update(lifecycle={}))
        t = pk.check_all(self.root)
        self.assertEqual(pk.lifecycle_keep(t), 5)
        self.edit("distribution/keep-two.yml", lambda d: d.update(lifecycle={"kept": 2}))
        self.fails("unknown key kept")

    def test_a_pipelines_own_keep(self):
        """An integer from 0, under lifecycle; the distribution files' keep (at least 2) doesn't change."""
        for n in (1, 7):
            self.edit("pipelines/hello.yml", lambda d, n=n: d.update(lifecycle={"keep": n}))
            t = pk.check_all(self.root)
            self.assertEqual(pk.recipe_keep(t, "hello"), n)
            self.assertEqual(pk.lifecycle_keep(t), 2)
        self.edit("pipelines/hello.yml", lambda d: d.update(lifecycle={"keep": -1}))
        self.fails("lifecycle keep ≥ 0")
        self.edit("pipelines/hello.yml", lambda d: d.update(lifecycle={"recycleDays": 1}))
        self.fails("unknown key recycleDays")

    def test_keep_zero_is_refused_while_a_launch_template_uses_the_recipe(self):
        """hello has a two-slots and a same-identity template, disabled ones too: none could be made. hello-ubuntu
        has no template."""
        self.edit("pipelines/hello-ubuntu.yml", lambda d: d.update(lifecycle={"keep": 0}))
        self.assertEqual(pk.recipe_keep(pk.check_all(self.root), "hello-ubuntu"), 0)
        self.edit("pipelines/hello.yml", lambda d: d.update(lifecycle={"keep": 0}))
        self.fails("recipe hello's images aren't published (pipelines/hello.yml: lifecycle keep 0)")

    def test_removed_keys_are_refused_by_name(self):
        """Keys an earlier pvebakery checked but never used: a tree that still has one fails, naming it."""
        for path, change, key in (
                ("infrastructure/default.yml", lambda d: d.update(logDir="/var/log/x"), "logDir"),
                ("infrastructure/default.yml", lambda d: d["network"].update(egress=["deb.debian.org"]), "egress"),
                ("distribution/every-node.yml", lambda d: d.update(nodes="all"), "nodes"),
                ("distribution/every-node.yml", lambda d: d.update(storage={"vm": "pvebakery:import"}), "storage"),
                ("pipelines/hello.yml", lambda d: d["schedule"].update(expression="daily"), "expression")):
            with self.subTest(key=key):
                with open(os.path.join(self.root, path), encoding="utf-8") as f:
                    before = f.read()
                self.edit(path, change)
                self.fails(f"{key} is no longer a key")
                with open(os.path.join(self.root, path), "w", encoding="utf-8") as f:
                    f.write(before)
                pk.check_all(self.root)

    def test_two_slots_need_two_vmids(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(vmids=[9001]))
        self.fails("vmids: 2 VMID(s) for two-slots")

    def test_vmids_are_unique_and_outside_build_ranges(self):
        with open(os.path.join(bakery.TREE, "launch-templates/hello.yml"), encoding="utf-8") as f:
            self.put("launch-templates/other.yml", {**yaml.safe_load(f), "name": "other", "vmids": [9002, 9003]})
        self.fails("VMID 9002 is also hello's")
        self.edit("launch-templates/other.yml", lambda d: d.update(vmids=[9800, 9003]))
        self.fails("VMID 9800 is in a build instance range")
        self.edit("launch-templates/other.yml", lambda d: d.update(vmids=[9999, 9003]))
        self.fails("VMID 9999 is in a build instance range")

    def test_a_template_kind_has_nothing_a_running_guest_needs(self):
        lt = "launch-templates/runner-ephemeral.yml"
        for bad, msg in (({"templates": [{"node": "node1", "vmids": [9021]}]}, "templates vmids: 2 VMIDs per node"),
                         ({"templates": [{"node": "node1", "vmids": [9021, 9021]}]}, "templates vmids: 2 VMIDs"),
                         ({"templates": [{"node": "node1", "vmids": [9021, 9800]}]}, "VMID 9800 is in a build"),
                         ({"templates": [{"node": "node1", "vmids": [9021, 9001]}]}, "VMID 9001 is also"),
                         ({"templates": [{"node": "node1", "vmids": [9021, 9022]},
                                         {"node": "node3", "vmids": [9022, 9023]}]}, "VMID 9022 is also"),
                         ({"templates": [{"node": "node1", "vmids": [9021, 9022]},
                                         {"node": "node1", "vmids": [9023, 9024]}]}, "one row each"),
                         ({"templates": []}, "templates: one row per node"),
                         ({"vmids": [9021, 9022]}, "unknown key"), ({"node": "node1"}, "unknown key"),
                         ({"network": {"bridge": "vmbr0", "vlan": None, "address": "dhcp",
                                       "mac": "00:00:5E:00:53:20"}}, "unknown key"),
                         ({"network": {"bridge": "vmbr0", "vlan": None, "address": "192.0.2.9/24"}}, "address: dhcp"),
                         ({"secrets": ["x"]}, "unknown key"), ({"ha": True, "replicate": True}, "unknown key"),
                         ({"healthCheck": {"command": "true"}}, "unknown key"),
                         ({"pin": "img-hello-1.0.0-1.qcow2"}, "pin: an image file of recipe github-actions-runner"),
                         ({"rootDiskGiB": 0}, "rootDiskGiB")):
            self.setUp()
            self.edit(lt, lambda d, b=bad: d.update(b))
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)
        self.setUp()
        self.edit(lt, lambda d: d.update(pin="img-github-actions-runner-1.0.0-1.qcow2"))
        pk.check_all(self.root)

    def test_lxc_launch_templates_same_identity_only(self):
        """An LXC recipe's guest is a container, same identity only (a two-slots container would be made once and
        never refreshed); a warm pool and a template stay VM-only; its pin is a .tar.zst; hostKey and swapMiB are a
        container's; no readBack."""
        lt = "launch-templates/hello-ct.yml"

        def two_slots(d):
            d.pop("hostname")   # a same-identity container's only
            d.update(refresh="two-slots", vmids=[9011, 9013], dataVolume=None,
                     network={"bridge": "vmbr0", "vlan": None, "address": "dhcp",
                              "macs": ["00:00:5E:00:53:13", "00:00:5E:00:53:14"]})
        self.edit(lt, two_slots)
        self.fails("same-identity for a container")
        self.setUp()
        self.edit(lt, lambda d: d.update(pin="img-hello-ct-1.0.0-2.tar.zst"))
        pk.check_all(self.root)
        for swap in (0, 512):
            self.setUp()
            self.edit(lt, lambda d, s=swap: d.update(swapMiB=s))
            pk.check_all(self.root)
        for rel, bad, msg in (
                (lt, {"pin": "img-hello-ct-1.0.0-2.qcow2"}, r"pin: .*img-hello-ct-<x.y.z>-<n>\.tar\.zst"),
                (lt, {"pin": "img-hello-1.0.0-1.tar.zst"}, "pin: an image file of recipe hello-ct"),
                (lt, {"hostKey": "hello-ct-ssh-host-ed25519.pub"}, "hostKey"),
                (lt, {"hostKey": "../ssh-host"}, "hostKey"),
                (lt, {"readBack": [{"from": "/var/lib/x/k.pub", "to": "k-active.pub"}]},
                 "readBack: not for a container"),
                (lt, {"refresh": "warm-pool"}, "unknown key|missing"),
                ("launch-templates/hello-same.yml", {"hostKey": "x"}, "hostKey: an LXC launch template's"),
                ("launch-templates/hello-same.yml", {"swapMiB": 0}, "swapMiB: an LXC launch template's"),
                (lt, {"swapMiB": -1}, "swapMiB: an LXC launch template's, an integer"),
                (lt, {"swapMiB": True}, "swapMiB: an LXC launch template's, an integer"),
                ("launch-templates/hello-pool.yml", {"recipe": "hello-ct"}, "recipe: a vm recipe"),
                ("launch-templates/runner-ephemeral.yml", {"recipe": "hello-ct"}, "recipe: a vm recipe")):
            self.setUp()
            self.edit(rel, lambda d, b=bad: d.update(b))
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)

    def test_a_cpu_weight_is_any_launch_templates_and_in_the_kernels_range(self):
        for name in ("hello-ct", "hello-same", "hello-dispatcher", "hello-pool", "runner-ephemeral"):
            lt = f"launch-templates/{name}.yml"
            for good in (1, 10000):
                with self.subTest(name, good=good):
                    self.setUp()
                    self.edit(lt, lambda d, v=good: d.update(cpuUnits=v))
                    pk.check_all(self.root)
            for bad in (0, 10001, True, "50", 1.5, None):
                with self.subTest(name, bad=bad):
                    self.setUp()
                    self.edit(lt, lambda d, v=bad: d.update(cpuUnits=v))
                    with self.assertRaisesRegex(pk.Invalid, f"{name}.yml: cpuUnits: an integer from 1 to 10000"):
                        pk.check_all(self.root)

    def test_a_containers_host_keys(self):
        """hostKey: a file name (an ed25519 key, as ever), or one or two {name, type} of different names and types."""
        lt = "launch-templates/hello-ct.yml"
        old, new = {"name": "ct-ed25519", "type": "ed25519"}, {"name": "ct-p384", "type": "ecdsa-p384"}
        for good in ([new], [old, new], [{"name": "ct-a", "type": "mldsa44-ed25519"},
                                         {"name": "ct-b", "type": "mldsa87-p384"}]):
            self.setUp()
            self.edit(lt, lambda d, g=good: d.update(hostKey=copy.deepcopy(g)))
            pk.check_all(self.root)
        for bad, msg in (([], "one or two keys"),
                         ([old, new, {"name": "c", "type": "mldsa87-p384"}], "one or two keys"),
                         ([old, dict(new, name="ct-ed25519")], "different names and different types"),
                         ([old, dict(new, type="ed25519")], "different names and different types"),
                         ([dict(new, name="ct-p384.pub")], "hostKey: name"),
                         ([dict(new, name="../x")], "hostKey: name"),
                         ([dict(new, name=5)], "hostKey: name"), ([dict(new, type="rsa")], "hostKey: type: one of"),
                         ([dict(new, type="ecdsa-p256")], "hostKey: type: one of"),
                         ([dict(new, type=["ed25519"])], "hostKey: type: one of"), ([{"name": "x"}], "missing type"),
                         (["ct-ed25519"], "expected a mapping"), ([dict(new, colour="blue")], "unknown key colour"),
                         (new, "hostKey: an LXC launch template's")):
            with self.subTest(bad=bad):
                self.setUp()
                self.edit(lt, lambda d, b=bad: d.update(hostKey=copy.deepcopy(b)))
                with self.assertRaisesRegex(pk.Invalid, msg):
                    pk.check_all(self.root)
        self.setUp()
        self.edit("launch-templates/hello-same.yml", lambda d: d.update(hostKey=[new]))
        self.fails("hostKey: an LXC launch template's")

    def test_key_types_of_a_read_back_and_a_pool(self):
        pool = "launch-templates/hello-pool.yml"
        edits = (("launch-templates/hello-dispatcher.yml", "readBack: type",
                  lambda d, t: d["readBack"][0].update(type=t)),
                 (pool, "authorizedKey: type", lambda d, t: d["authorizedKey"].update(type=t)),
                 (pool, "hostKeyType", lambda d, t: d.update(hostKeyType=t)))
        for rel, what, fn in edits:
            for t in pk.KEY_TYPES:
                self.setUp()
                self.edit(rel, lambda d, f=fn, t=t: f(d, t))
                pk.check_all(self.root)
            for t in ("ssh-ed25519", "rsa", None, ["ed25519"]):
                with self.subTest(what, type=t):
                    self.setUp()
                    self.edit(rel, lambda d, f=fn, t=t: f(d, t))
                    self.fails(f"{what}: one of ed25519, ecdsa-p384, mldsa44-ed25519, mldsa87-p384")

    def test_runner_keys(self):
        """replaces, githubRunner, haRule: a VM's same identity only (haRule a container's or a two-slots one's too);
        the registration's argv can't carry a shell; the helper is a name, not a path."""
        lt = "launch-templates/hello-same.yml"
        ok = {"replaces": "ct:100", "haRule": "node1-first", "ha": True, "replicate": True,
              "githubRunner": {"app": "github-app", "register": ["/usr/bin/env", "S=/x", "/x/register.sh"]}}
        self.edit(lt, lambda d: d.update(ok))
        pk.check_all(self.root)
        for rel, bad, msg in (
                (lt, {"replaces": "ct:9003"}, "replaces: ct:<vmid> or vm:<vmid>, another guest's"),
                (lt, {"replaces": "lxc:100"}, "replaces: ct:<vmid>"),
                (lt, {"haRule": "node1-first", "ha": False, "replicate": False}, "haRule: an HA rule's name, with ha"),
                (lt, {"githubRunner": {"app": "x", "register": ["register.sh"]}}, "githubRunner register"),
                (lt, {"githubRunner": {"app": "x", "register": ["/r.sh", "a b"]}}, "githubRunner register"),
                (lt, {"githubRunner": {"app": "x", "register": ["/r.sh", "$(id)"]}}, "githubRunner register"),
                (lt, {"githubRunner": {"app": "x", "register": []}}, "githubRunner register"),
                (lt, {"githubRunner": {"app": "../x", "register": ["/r.sh"]}}, "githubRunner app"),
                (lt, {"githubRunner": {"app": "x"}}, "missing|githubRunner"),
                ("launch-templates/hello.yml", {"replaces": "ct:100"}, "a VM's same-identity launch template only"),
                ("launch-templates/hello.yml", {"replaces": "ct:100", "haRule": "node1-first"},
                 "a VM's same-identity launch template only"),
                ("launch-templates/hello-ct.yml", {"replaces": "ct:100"},
                 "a VM's same-identity launch template only"),
                ("launch-templates/hello-ct.yml", {"githubRunner": {"app": "x", "register": ["/r.sh"]}},
                 "a VM's same-identity launch template only")):
            self.setUp()
            self.edit(rel, lambda d, b=bad: d.update(b))
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)
        self.setUp()   # a container's haRule is fine (hello-ct-hook has ha)
        self.edit("launch-templates/hello-ct-hook.yml", lambda d: d.update(haRule="node2-first"))
        pk.check_all(self.root)
        self.setUp()   # so is a two-slots template's
        self.edit("launch-templates/hello.yml", lambda d: d.update(haRule="hello-prefer-node2", ha=True,
                                                                   replicate=True))
        pk.check_all(self.root)

    def test_launch_hook(self):
        """launchHook: a same-identity container's, naming a script in launch-hooks/."""
        self.edit("launch-templates/hello-ct.yml", lambda d: d.update(launchHook="hello-hook"))
        pk.check_all(self.root)
        for rel, bad in (("launch-templates/hello-ct.yml", {"launchHook": "nope"}),
                         ("launch-templates/hello-ct.yml", {"launchHook": "../hello-hook"}),
                         ("launch-templates/hello-ct.yml", {"launchHook": "hello-hook.sh"}),
                         ("launch-templates/hello-same.yml", {"launchHook": "hello-hook"}),
                         ("launch-templates/hello.yml", {"launchHook": "hello-hook"})):
            self.setUp()
            self.edit(rel, lambda d, b=bad: d.update(b))
            self.fails("launchHook: a same-identity container's")

    def test_a_pin_is_a_vm_image(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(pin="img-hello-1.0.0-1.tar.zst"))
        self.fails("pin: an image file of recipe hello")

    def test_launch_template_needs_a_pipeline(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(recipe="nobody-builds-this"))
        self.fails("no pipeline builds recipe nobody-builds-this")

    def test_launch_extras(self):
        lt = "launch-templates/hello.yml"
        self.edit(lt, lambda d: d.update(secrets=[{"from": "deploy-keys/o/r/worker", "as": "deploy-key.r"}],
                                         files=[{"path": "/etc/pvebakery/role", "content": "x\n"},
                                                {"path": "/etc/pvebakery/library/x", "content": "x\n"}],
                                         readBack=[{"from": "/var/lib/x/k.pub", "to": "k-active.pub"}],
                                         handoverCheck={"command": "true"}, launchCommand="true", rootDiskGiB=10))
        pk.check_all(self.root)
        for bad, msg in (({"secrets": [{"from": "../../etc/shadow", "as": "x"}]}, "secrets"),
                         ({"secrets": [{"from": "a/.hidden", "as": "x"}]}, "secrets"),
                         ({"secrets": [{"from": "a", "as": "x/y"}]}, "secrets"),
                         ({"secrets": ["a", {"from": "b", "as": "a"}]}, "each name in the guest once"),
                         ({"files": [{"path": "/etc/pvebakery/secrets/x", "content": "y"}]}, "files"),
                         # the baseline never skips an entry named like code: every audit would report it
                         ({"secrets": ["lib"]}, "secrets: lib is named like a directory of code"),
                         ({"secrets": [{"from": "a", "as": "SBin"}]},
                          "secrets: SBin is named like a directory of code"),
                         ({"files": [{"path": "/etc/pvebakery/app/lib/m.py", "content": "y"}]},
                          "files: /etc/pvebakery/app/lib/m.py: lib is named like a directory of code"),
                         ({"files": [{"path": "/etc/pvebakery/libexec", "content": "y"}]},
                          "libexec is named like a directory of code"),
                         ({"files": [{"path": "/etc/x'; rm -rf /", "content": "y"}]}, "files"),
                         ({"files": [{"path": "/etc/x", "knownHost": "h.example.com", "from": "k"}]}, ".pub"),
                         ({"files": [{"path": "/etc/x", "content": "y", "from": "k.pub"}]}, "content"),
                         ({"readBack": [{"from": "relative", "to": "k-active.pub"}]}, "readBack"),
                         ({"readBack": [{"from": "/var/lib/x/k.pub", "to": "api-token"}]}, "active.pub"),
                         ({"rootDiskGiB": 0}, "rootDiskGiB")):
            self.setUp()
            self.edit(lt, lambda d, b=bad: d.update(b))
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)

    def test_two_slots_have_a_mac_each(self):
        lt = "launch-templates/hello.yml"
        self.edit(lt, lambda d: d["network"].update(macs=["00:00:5E:00:53:05", "00:00:5E:00:53:06"]))
        pk.check_all(self.root)
        for net, msg in (({"mac": "00:00:5E:00:53:05"}, "mac"), ({"macs": ["00:00:5E:00:53:05"] * 2}, "macs"),
                         ({"macs": ["00:00:5E:00:53:05"]}, "macs"),
                         ({"macs": [["00:00:5E:00:53:05"], "00:00:5E:00:53:06"]}, "macs"),
                         ({"address": "192.0.2.9/24"}, "address: dhcp for two-slots")):
            self.setUp()
            self.edit(lt, lambda d, n=net: d["network"].update(n))
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)
        self.setUp()
        self.edit("launch-templates/hello-same.yml",
                  lambda d: d.update(readBack=[{"from": "/k.pub", "to": "k-active.pub"}]))
        with self.assertRaisesRegex(pk.Invalid, "two-slots only"):
            pk.check_all(self.root)

    def test_handover_check_goes_with_read_back(self):
        lt = "launch-templates/hello-dispatcher.yml"
        for edit in (lambda d: d.pop("handoverCheck"), lambda d: d.update(handoverCheck={"command": ""}),
                     lambda d: d.update(handoverCheck={"command": "x", "y": 1})):
            self.setUp()
            self.edit(lt, edit)
            with self.assertRaisesRegex(pk.Invalid, "handoverCheck|unknown key"):
                pk.check_all(self.root)
        self.setUp()
        self.edit("launch-templates/hello.yml", lambda d: d.update(handoverCheck={"command": "true"}))
        with self.assertRaisesRegex(pk.Invalid, "handoverCheck: with readBack"):
            pk.check_all(self.root)

    def test_warm_pool_rows(self):
        lt = "launch-templates/hello-pool.yml"
        for edit, msg in ((lambda d: d["workers"][1].update(mac=d["workers"][0]["mac"]), "one each"),
                          (lambda d: d["workers"][1].update(vmid=9051), "VMID 9051 is also"),
                          (lambda d: d["workers"][0].update(vmid=9810), "build instance range"),
                          (lambda d: d.pop("acl"), "acl"),
                          (lambda d: d.update(dispatcher="hello-same"), "dispatcher: a two-slots"),
                          (lambda d: d.update(ha=True), "ha"),
                          (lambda d: d["network"].update(address="192.0.2.53/24"), "address: dhcp"),
                          (lambda d: d.update(recipe="hello-ct"), "recipe: a vm recipe")):
            self.setUp()
            self.edit(lt, edit)
            with self.assertRaisesRegex(pk.Invalid, msg):
                pk.check_all(self.root)

    def test_guest_name_is_a_hostname(self):
        for lt in ("launch-templates/hello.yml", "launch-templates/hello-pool.yml"):
            self.setUp()
            self.edit(lt, lambda d: d.update(guestName="pool-worker"))
            pk.check_all(self.root)
            for bad in ("Worker", "pool_worker", "-x", "x-", "x", "a" * 43, 7):
                self.setUp()
                self.edit(lt, lambda d, b=bad: d.update(guestName=b))
                with self.assertRaisesRegex(pk.Invalid, "guestName", msg=repr(bad)):
                    pk.check_all(self.root)

    def rename(self, old, new, **more):
        """Launch template <old> as <new>, its file too, with <more> set (None: the key removed)."""
        rel = f"launch-templates/{new}.yml"
        os.rename(os.path.join(self.root, "launch-templates", f"{old}.yml"), os.path.join(self.root, rel))

        def change(d):
            d.update(more, name=new)
            for k in [k for k, v in more.items() if v is None]:
                del d[k]
        self.edit(rel, change)
        return rel

    def test_a_guests_name_with_its_vmid_fits_in_a_hostname(self):
        """<name>-<vmid> is a guest's hostname: 63 characters at most, as for a pipeline's build instances."""
        for old, more in (("hello-same", {}), ("hello-pool", {"guestName": None})):
            with self.subTest(old=old):
                self.setUp()
                self.rename(old, "x" * 58, **more)   # and -<4 digits>: 63
                pk.check_all(self.root)
                self.setUp()
                rel = self.rename(old, "x" * 59, **more)
                self.fails(f"{rel}: its guest's name ({'x' * 59}-90")
                self.edit(rel, lambda d: d.update(guestName="short"))
                pk.check_all(self.root)
        self.setUp()
        self.rename("hello-ct", "x" * 63)   # launched as its hostname
        self.rename("runner-ephemeral", "y" * 63, guestName=None)   # a template VM never starts
        pk.check_all(self.root)

    def test_a_bridge_is_a_name_proxmox_takes(self):
        """What pve-bridge-id takes (PVE::JSONSchema), SDN vnets included; a comma would add net0 options."""
        for rel in ("infrastructure/default.yml", "launch-templates/hello.yml", "launch-templates/hello-pool.yml",
                    "launch-templates/runner-ephemeral.yml"):
            for bad in ("vmbr0,firewall=1", "vmbr0 ", "vmbr0\n", "br/0", "", None, 0):
                with self.subTest(rel=rel, bad=bad):
                    self.setUp()
                    self.edit(rel, lambda d, b=bad: d["network"].update(bridge=b))
                    self.fails(f"{rel}: network bridge")
            for good in ("vmbr0.10", "my_bridge", "br-lan", "vnet1", "1"):
                with self.subTest(rel=rel, good=good):
                    self.setUp()
                    self.edit(rel, lambda d, g=good: d["network"].update(bridge=g))
                    pk.check_all(self.root)

    def test_files_may_not_name_the_secrets_directory(self):
        self.edit("launch-templates/hello.yml",
                  lambda d: d.update(files=[{"path": "/etc/pvebakery/secrets", "content": "x\n"}]))
        self.fails("files: an absolute path (not /etc/pvebakery/secrets")

    def test_schema_version_is_not_a_boolean(self):
        for bad in (True, "1", 2):
            with self.subTest(bad=bad):
                self.setUp()
                self.edit("components/hello/1.0.0.yml", lambda d, b=bad: d.update(schemaVersion=b))
                self.fails("schemaVersion must be 1.0")
        for good in (1.0, "1.0", 1):
            with self.subTest(good=good):
                self.setUp()
                self.edit("components/hello/1.0.0.yml", lambda d, g=good: d.update(schemaVersion=g))
                pk.check_all(self.root)

    def test_hostname_is_a_same_identity_containers_only(self):
        # A one-of-a-kind container launches as its own name (hello-ct), not <guestName>-<vmid>
        self.edit("launch-templates/hello-ct.yml", lambda d: d.update(hostname="hello-two"))
        pk.check_all(self.root)
        for bad in ("Hello", "hello_ct", "-x", "x-", "x", "a" * 43, 7):
            self.setUp()
            self.edit("launch-templates/hello-ct.yml", lambda d, b=bad: d.update(hostname=b))
            with self.assertRaisesRegex(pk.Invalid, "hostname", msg=repr(bad)):
                pk.check_all(self.root)
        self.setUp()
        self.edit("launch-templates/hello-ct-hook.yml", lambda d: d.update(hostname="hello-ct"))
        with self.assertRaisesRegex(pk.Invalid, "hostname: hello-ct is also hello-ct-hook's"):
            pk.check_all(self.root)
        for vm in ("launch-templates/hello.yml", "launch-templates/hello-dispatcher.yml"):
            self.setUp()
            self.edit(vm, lambda d: d.update(hostname="x1"))
            with self.assertRaisesRegex(pk.Invalid, "hostname", msg=vm):
                pk.check_all(self.root)

    def test_secrets_are_names_not_values(self):
        self.edit("launch-templates/hello.yml", lambda d: d.update(secrets=["webhook https://x"]))
        self.fails("secrets: names of files")


class Strict(bakery.TreeCase):
    """What check refuses so a tree never means something other than it says (the pre-release docs audit)."""
    COMP = "components/hello/1.0.0.yml"

    def raw(self, rel, text):
        with open(os.path.join(self.root, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def test_a_key_twice_or_an_alias_is_refused(self):
        self.raw("distribution/every-node.yml", "name: every-node\nname: other\nlifecycle: {keep: 3}\n")
        self.fails("key 'name' twice")
        self.setUp()
        self.raw("distribution/every-node.yml", "name: &n every-node\ndescription: *n\nlifecycle: {keep: 3}\n")
        self.fails("aliases aren't allowed")
        self.setUp()
        self.raw("distribution/every-node.yml", "name: every-node\n<<: {description: x}\nlifecycle: {keep: 3}\n")
        self.fails("merge keys (<<) aren't allowed")

    def test_a_recipes_data_volume_is_refused_by_name(self):
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(dataVolume={"sizeGiB": 1, "mountPoint": "/srv/x"}))
        self.fails("dataVolume is no longer a key (a recipe's never made one")

    def test_a_parameter_default_is_a_string(self):
        self.edit(self.COMP, lambda d: d["parameters"][1]["port"].update(default=8080))
        self.fails("default must be a string")

    def test_a_dotted_placeholder_is_refused(self):
        self.edit(self.COMP, lambda d: d["phases"][0]["steps"][1]["inputs"][0].update(
            content="{{ build.Page.outputs }}"))
        self.fails("no AWSTOE built-in variables")

    def test_a_go_template_in_a_command_is_left_alone(self):
        self.edit(self.COMP, lambda d: d["phases"][0]["steps"].append(
            {"name": "Ps", "action": "ExecuteBash",
             "inputs": {"commands": ["docker ps --format '{{.Names}}'", "podman inspect -f '{{ .State.Status }}' x"]}}))
        pk.check_all(self.root)

    def test_a_reboot_takes_no_step_options(self):
        self.edit(self.COMP, lambda d: d["phases"][0]["steps"].append(
            {"name": "Again", "action": "Reboot", "inputs": {}, "maxAttempts": 2}))
        self.fails("a Reboot step takes no onFailure")

    def test_a_container_is_same_identity(self):
        self.edit("launch-templates/hello-ct.yml", lambda d: d.update(refresh="two-slots", vmids=[9011, 9012]))
        self.fails("same-identity for a container")

    def test_addresses_are_real_ones(self):
        for rel, change, msg in (
                ("launch-templates/hello-same.yml", lambda d: d["network"].update(address="192.0.2.300/24"),
                 "address:"),
                ("launch-templates/hello-same.yml", lambda d: d["network"].update(address="192.0.2.13/33"), "address:"),
                ("launch-templates/hello-same.yml", lambda d: d["network"].update(address="192.0.2.013/24"),
                 "address:"),
                ("launch-templates/hello-same.yml", lambda d: d["network"].update(address="192.0.2.\u0661/24"),
                 "address:"),
                ("launch-templates/hello-same.yml", lambda d: d.update(node="node 2"), "node: the guest's home node"),
                ("launch-templates/hello-same.yml", lambda d: d["network"].update(gateway="192.0.2.256"), "gateway:"),
                ("launch-templates/hello.yml", lambda d: d["network"].update(gateway="192.0.2.1"),
                 "gateway: only with a static address")):
            with self.subTest(msg=msg):
                self.setUp()
                self.edit(rel, change)
                self.fails(msg)

    def test_the_build_node_is_a_node_name(self):
        self.edit("infrastructure/default.yml", lambda d: d.update(node="node 1; rm"))
        self.fails("node: a node name, or runner")
        self.setUp()
        self.edit("infrastructure/default.yml", lambda d: d.update(node="Node1"))   # as the site config allows
        pk.check_all(self.root)

    def test_not_utf8_says_so(self):
        with open(os.path.join(self.root, "distribution/every-node.yml"), "wb") as f:
            f.write(b"name: every-node\ndescription: \xff\nlifecycle: {keep: 3}\n")
        self.fails("not UTF-8 text")

    def test_an_odd_tag_is_not_yaml_not_a_crash(self):
        for odd in ("!!map x", "{keep: !!int x}", "{keep: !!bool x}", "{keep: !!timestamp x}"):
            with self.subTest(odd=odd):
                self.setUp()
                self.raw("distribution/every-node.yml", f"name: every-node\nlifecycle: {odd}\n")
                self.fails("not YAML")

    def test_deep_nesting_is_not_yaml_not_a_crash(self):
        # PyYAML composes recursively: a few hundred nested [ would be a RecursionError (tests/fuzz/)
        self.raw("distribution/every-node.yml", "name: every-node\nlifecycle: " + "[" * 2000 + "]" * 2000 + "\n")
        self.fails("not YAML: nested too deeply")


class PreferredNode(bakery.TreeCase):
    """infrastructure preferredNode: a node name, only beside node: runner (the fallback)."""

    def test_the_fixture_prefers_node2(self):
        self.assertEqual(pk.check_all(self.root)["infrastructure"]["preferred"].get("preferredNode"), "node2")
        self.assertNotIn("preferredNode", pk.check_all(self.root)["infrastructure"]["default"])

    def test_only_with_the_runner_as_fallback(self):
        self.edit("infrastructure/preferred.yml", lambda d: d.update(node="node3"))
        self.fails("preferredNode: a node name, only with node: runner")

    def test_a_node_name(self):
        self.edit("infrastructure/preferred.yml", lambda d: d.update(preferredNode="node 2; rm"))
        self.fails("preferredNode: a node name")


class ComponentFiles(bakery.TreeCase):
    """components/<name>/<x.y.z>/: a version's own files."""

    def files(self, version="1.0.0", **content):
        d = os.path.join(self.root, "components", "hello", version)
        os.makedirs(d, exist_ok=True)
        for name, text in content.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(text)
        return d

    def test_a_version_directory_is_packed(self):
        self.files(run_me="#!/bin/sh\necho hi\n", data="x\n")
        os.chmod(os.path.join(self.root, "components", "hello", "1.0.0", "run_me"), 0o700)
        b64 = pk.check_all(self.root)["component_files"][("hello", "1.0.0")]
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz") as t:
            members = {m.name: (m.mode, m.uid, m.mtime) for m in t.getmembers()}
        self.assertEqual(members, {"data": (0o644, 0, 0), "run_me": (0o755, 0, 0)}, "sorted, root, time 0, 644/755")

    def test_the_fixtures_files_are_packed_with_their_subdirectory(self):
        b64 = pk.check_all(self.root)["component_files"][("hello-files", "1.0.0")]
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz") as t:
            self.assertEqual(sorted(m.name for m in t.getmembers()), ["bin/hello-check", "hello.conf"])

    def test_the_same_files_give_the_same_archive(self):
        d = self.files(a="1\n")
        first = pk.check_all(self.root)["component_files"]
        os.utime(os.path.join(d, "a"), (1, 1))
        self.assertEqual(pk.check_all(self.root)["component_files"], first)

    def test_no_files_no_entry(self):
        self.assertNotIn(("hello", "1.0.0"), pk.check_all(self.root)["component_files"])

    def test_files_need_their_version(self):
        self.files("9.9.9", a="1\n")
        self.fails("files for a version with no 9.9.9.yml")

    def test_no_symlinks(self):
        d = self.files(a="1\n")
        os.symlink("/etc/passwd", os.path.join(d, "b"))
        self.fails("plain files only")

    def test_a_chunk_leaves_room_in_one_agent_call(self):
        self.assertEqual(pk.AGENT_INPUT_MAX, 64 * 1024, "Proxmox's input-data maxLength")
        self.assertLessEqual(pk.COMPONENT_CHUNK + 8 * 1024, pk.AGENT_INPUT_MAX, "8 KiB for the script and wrapper")

    def test_over_one_agent_call_is_fine(self):
        # More than one call's worth is uploaded in chunks
        self.files(a=os.urandom(50 * 1024).hex())   # 100 KiB of hex: about 55 KiB gzip'd, 73 KiB as base64
        b64 = pk.check_all(self.root)["component_files"][("hello", "1.0.0")]
        self.assertGreater(len(b64), 64 * 1024)

    def test_too_big_to_upload(self):
        self.files(a=os.urandom(2 * 1024).hex())
        bakery.patch(self, "COMPONENT_FILES_MAX", 1024)
        self.fails("too many guest-agent calls to upload")

    def test_no_symlinked_version_directory(self):
        os.symlink(os.path.join(self.root, "recipes"), os.path.join(self.root, "components", "hello", "1.0.0"))
        self.fails("plain files only")

    def test_test_secrets_cant_be_dot_names(self):
        for bad in (".", "..", ".hidden"):
            self.edit("pipelines/hello.yml", lambda d, b=bad: d.update(testSecrets=[b]))
            self.fails("testSecrets: names of files")

    def test_no_symlinked_directories(self):
        d = self.files(a="1\n")
        os.symlink("/etc", os.path.join(d, "etc"))
        self.fails("plain files only")

    def test_test_secrets_are_names_not_values(self):
        self.edit("pipelines/hello.yml", lambda d: d.update(testSecrets=["a b"]))
        self.fails("testSecrets: names of files")


class EveryProblemCase(bakery.TreeCase):
    """A broken tree's whole problem list. No tests of its own."""

    def problems(self):
        with self.assertRaises(pk.Problems) as cm:
            pk.check_all(self.root)
        self.assertEqual(str(cm.exception), "\n".join(cm.exception.lines))
        return cm.exception.lines


class UnreadableFiles(EveryProblemCase):
    """A file or directory of the tree that can't be read is one line of the problem list naming it, never a traceback,
    and nothing that refers to it is told it doesn't exist. The tests may run as root, whom no mode stops, so a refused
    read is a patched open(), listdir() or scandir()."""

    def refuse(self, module, name, rel):
        """<module>.<name> raises PermissionError for the tree's <rel>, for the rest of the test."""
        real, path = getattr(module, name), os.path.join(self.root, rel)

        def call(*a, **kw):
            if a and a[0] == path:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            return real(*a, **kw)
        p = mock.patch.object(module, name, call)
        p.start()
        self.addCleanup(p.stop)

    def test_a_dangling_symlink(self):
        for rel in ("distribution/every-node.yml", "infrastructure/default.yml", "pipelines/hello.yml",
                    "launch-templates/hello.yml", "recipes/hello/1.0.0.yml", "components/hello/1.0.0.yml",
                    "components/hello-files/1.0.0.yml"):
            with self.subTest(rel=rel):
                self.setUp()
                os.remove(os.path.join(self.root, rel))
                os.symlink("/nonexistent/x.yml", os.path.join(self.root, rel))
                self.assertEqual(self.problems(), [f"{rel}: can't be read: No such file or directory"])

    def test_a_directory_named_as_a_document(self):
        rels = ["components/hello/9.9.9.yml", "recipes/hello/9.9.9.yml", "distribution/extra.yml"]
        for rel in rels:
            os.mkdir(os.path.join(self.root, rel))
        self.assertEqual(self.problems(), [f"{rel}: can't be read: Is a directory" for rel in rels])

    def test_a_refused_document(self):
        self.refuse(builtins, "open", "distribution/every-node.yml")
        self.assertEqual(self.problems(), ["distribution/every-node.yml: can't be read: Permission denied"])

    def test_a_refused_recipe_or_component_directory(self):
        for rel in ("recipes/hello", "components/hello"):
            with self.subTest(rel=rel):
                self.setUp()
                self.refuse(os, "listdir", rel)
                self.assertEqual(self.problems(), [f"{rel}: can't be read: Permission denied"])

    def test_a_refused_component_file(self):
        rel = "components/hello-files/1.0.0/bin/hello-check"
        self.refuse(builtins, "open", rel)
        self.assertEqual(self.problems(), [f"{rel}: can't be read: Permission denied"])

    def test_a_refused_component_subdirectory_is_not_packed_as_empty(self):
        """os.walk skips a directory it can't list: the image would be built without its files."""
        rel = "components/hello-files/1.0.0/bin"
        self.refuse(os, "scandir", rel)
        self.assertEqual(self.problems(), [f"{rel}: can't be read: Permission denied"])


class EveryProblem(EveryProblemCase):
    """check reports every problem it can in one run, as a linter does, each line as it always was: every unknown
    or removed key in every document, and each document's first other problem. A document whose cross-references
    need one that failed says nothing more (no "doesn't exist" for a file that's there but broken)."""

    def test_every_unknown_and_removed_key_in_one_run(self):
        """A tree migrating across a release that dropped keys: all of them at once, each named once (a removed key
        isn't also an unknown one), from every kind of document."""
        def infra(d):
            d.update(logDir="/var/log/x")
            d["network"].update(egress=["deb.example.org"])
        self.edit("infrastructure/default.yml", infra)
        self.edit("distribution/every-node.yml", lambda d: d.update(nodes="all", storage={"vm": "x"}))
        for p in ("hello", "hello-ct"):
            self.edit(f"pipelines/{p}.yml", lambda d: d["schedule"].update(expression="daily"))
        for rel in ("components/hello/1.0.0.yml", "recipes/hello/1.0.0.yml", "launch-templates/hello.yml",
                    "launch-templates/hello-pool.yml"):
            self.edit(rel, lambda d: d.update(colour="blue"))
        gone = pk.REMOVED
        self.assertEqual(sorted(self.problems()), sorted([
            f"infrastructure/default.yml: logDir is no longer a key ({gone['logDir']}): delete it",
            f"infrastructure/default.yml: network: egress is no longer a key ({gone['egress']}): delete it",
            f"distribution/every-node.yml: nodes is no longer a key ({gone['nodes']}): delete it",
            f"distribution/every-node.yml: storage is no longer a key ({gone['storage']}): delete it",
            f"pipelines/hello.yml: schedule: expression is no longer a key ({gone['expression']}): delete it",
            f"pipelines/hello-ct.yml: schedule: expression is no longer a key ({gone['expression']}): delete it",
            "components/hello/1.0.0.yml: unknown key colour",
            "recipes/hello/1.0.0.yml: unknown key colour",
            "launch-templates/hello.yml: unknown key colour",
            "launch-templates/hello-pool.yml: unknown key colour",
        ]))

    def test_each_documents_first_problem_and_no_knock_on(self):
        """Three broken documents, each reported; the pipelines and launch templates that refer to them are skipped,
        not told their recipe, infrastructure or pipeline doesn't exist."""
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(colour="blue", rootDiskGiB=0))
        with open(os.path.join(self.root, "infrastructure", "preferred.yml"), "w", encoding="utf-8") as f:
            f.write("name: [preferred\n")
        self.edit("pipelines/hello-ct.yml", lambda d: d["schedule"].update(expression="daily", maxAgeDays=45))
        lines = self.problems()
        self.assertIn("recipes/hello/1.0.0.yml: unknown key colour", lines)
        self.assertIn("recipes/hello/1.0.0.yml: rootDiskGiB must be a positive integer", lines)
        self.assertIn(f"pipelines/hello-ct.yml: schedule: expression is no longer a key ({pk.REMOVED['expression']}): "
                      f"delete it", lines)
        self.assertIn("pipelines/hello-ct.yml: maxAgeDays: 1 to 30 (at least monthly)", lines)
        self.assertTrue(any(x.startswith("infrastructure/preferred.yml: not YAML") for x in lines), lines)
        self.assertEqual(len(lines), 5, lines)
        for x in lines:
            self.assertTrue(x.startswith(("recipes/hello/", "infrastructure/preferred.yml", "pipelines/hello-ct.yml")),
                            x)

    def test_a_nested_unknown_key_beside_another_problem(self):
        """A launch template's network and healthCheck keys are checked before the rest: a typo there is named even
        when another of its values is wrong too."""
        def lt(d):
            d.update(refreshWindow="soon")
            d["network"].update(colour="blue")
            d["healthCheck"].update(colour="blue")
        self.edit("launch-templates/hello.yml", lt)
        lines = self.problems()
        self.assertIn("launch-templates/hello.yml: network: unknown key colour", lines)
        self.assertIn("launch-templates/hello.yml: healthCheck: unknown key colour", lines)
        self.assertTrue(any(x.startswith("launch-templates/hello.yml: refreshWindow: HH:MM-HH:MM") for x in lines),
                        lines)
        self.assertEqual(len(lines), 3, lines)

    def test_unknown_keys_deeper_in_are_named_beside_the_first_problem(self):
        """A typo in a step, a list entry or a mapping deeper in is named even when the document's check ends earlier
        on another problem (here one checked before the typo's own mapping), and named once."""
        def colour(d):
            d["colour"] = "blue"

        def component(d):
            colour(d["phases"][0]["steps"][0])
            d["schemaVersion"] = 2

        def recipe(d):
            colour(d["components"][0])
            d["rootDiskGiB"] = 0

        def pool(d):
            for k in ("authorizedKey", "acl", "pool"):
                colour(d[k])
            colour(d["workers"][0])
            d["cores"] = 0

        def runner(d):
            colour(d["githubRunner"])
            d["refreshWindow"] = "soon"

        def dispatcher(d):
            colour(d["secrets"][1])
            colour(d["readBack"][0])
            colour(d["handoverCheck"])
            d["refreshWindow"] = "soon"
        cases = [
            ("components/hello/1.0.0.yml", component, ["phase build: step: unknown key colour"],
             "schemaVersion must be 1.0"),
            ("recipes/hello/1.0.0.yml", recipe, ["component: unknown key colour"],
             "rootDiskGiB must be a positive integer"),
            ("launch-templates/hello-pool.yml", pool,
             ["worker: unknown key colour", "authorizedKey: unknown key colour", "acl: unknown key colour",
              "pool: unknown key colour"], "cores ≥ 1, memoryMiB ≥ 256"),
            ("launch-templates/runner-persistent.yml", runner, ["githubRunner: unknown key colour"],
             "refreshWindow: HH:MM-HH:MM"),
            ("launch-templates/hello-dispatcher.yml", dispatcher,
             ["secret: unknown key colour", "readBack: unknown key colour", "handoverCheck: unknown key colour"],
             "refreshWindow: HH:MM-HH:MM"),
        ]
        for rel, fn, unknown, first in cases:
            with self.subTest(rel=rel):
                self.setUp()
                self.edit(rel, fn)
                lines = self.problems()
                self.assertEqual(lines[:-1], [f"{rel}: {x}" for x in unknown])
                self.assertTrue(lines[-1].startswith(f"{rel}: {first}"), lines)

    def test_a_broken_recipe_directory_is_one_problem(self):
        """recipes/<name> that isn't a directory: its pipeline isn't told the recipe doesn't exist, nor its launch
        templates that no pipeline builds it."""
        shutil.rmtree(os.path.join(self.root, "recipes", "hello"))
        with open(os.path.join(self.root, "recipes", "hello"), "w", encoding="utf-8") as f:
            f.write("x\n")
        self.assertEqual(self.problems(), ["recipes/hello: expected a directory <name>/"])
        self.setUp()   # a file directly under components/ too, and nothing reads it as a component's directory
        with open(os.path.join(self.root, "components", "README.md"), "w", encoding="utf-8") as f:
            f.write("x\n")
        self.assertEqual(self.problems(), ["components/README.md: expected a directory <name>/"])

    def test_a_recipe_version_with_no_kind_is_one_problem(self):
        """A warm pool's or template VMs' recipe must be a VM's in every version: one that says no kind, or another,
        is its own problem, not also a KeyError or "a vm recipe" on each launch template."""
        for recipe in ("hello-files", "github-actions-runner"):
            for change, msg in ((lambda d: d.pop("kind"), "missing kind"),
                                (lambda d: d.update(kind="pod"), "kind must be vm or lxc")):
                with self.subTest(recipe=recipe, msg=msg):
                    self.setUp()
                    d = os.path.join(self.root, "recipes", recipe)
                    shutil.copy(os.path.join(d, "1.0.0.yml"), os.path.join(d, "9.0.0.yml"))
                    self.edit(f"recipes/{recipe}/9.0.0.yml", lambda x, c=change: (x.update(version="9.0.0"), c(x)))
                    self.assertEqual(self.problems(), [f"recipes/{recipe}/9.0.0.yml: {msg}"])

    def test_a_rejected_component_directory_with_files_is_one_problem(self):
        """components/<bad name>/ with a <x.y.z>/ files directory: named once, not again as files for a version with
        no .yml, and the files check goes on to the next component."""
        for d in (("Bad_Name", "1.0.0"), ("hello", "9.9.9")):
            os.makedirs(os.path.join(self.root, "components", *d))
            with open(os.path.join(self.root, "components", *d, "a"), "w", encoding="utf-8") as f:
                f.write("x\n")
        self.assertEqual(self.problems(), ["components/Bad_Name: expected a directory <name>/",
                                           "components/hello/9.9.9/: files for a version with no 9.9.9.yml"])

    def test_the_command_prints_each_and_exits_non_zero(self):
        self.edit("recipes/hello/1.0.0.yml", lambda d: d.update(colour="blue"))
        self.edit("distribution/every-node.yml", lambda d: d.update(nodes="all"))
        env = {k: v for k, v in os.environ.items() if k != "PVEBAKERY_CONFIG"}
        p = subprocess.run([sys.executable, "-I", bakery.BIN, "--config", bakery.SITE_CONFIG, "--root", self.root,
                            "check"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(1, p.returncode, p.stderr)
        self.assertIn("pvebakery: recipes/hello/1.0.0.yml: unknown key colour\n", p.stderr)
        self.assertIn(f"pvebakery: distribution/every-node.yml: nodes is no longer a key ({pk.REMOVED['nodes']}): "
                      f"delete it\n", p.stderr)
        self.assertNotIn("ok:", p.stdout)

    def test_outside_check_all_the_first_problem_raises(self):
        """keys() and removed() used elsewhere (a build's own records) raise at once, as before: a missing key before
        an unknown one."""
        with self.assertRaisesRegex(pk.Invalid, r"^w: unknown key b$"):
            pk.keys({"a": 1, "b": 2}, "w", ("a",))
        with self.assertRaisesRegex(pk.Invalid, r"^w: missing a$"):
            pk.keys({"b": 2}, "w", ("a",))
        with self.assertRaisesRegex(pk.Invalid, r"^w: logDir is no longer a key"):
            pk.removed({"logDir": "/x"}, "w", "logDir")
