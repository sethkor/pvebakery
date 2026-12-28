"""The example trees (examples/<name>/) and the test tree (tests/fixtures/tree/): well formed, consistent, site-free by
convention, and in step with each other and with the examples' READMEs.

pvebakery's own validator is the real check of a tree (its schema, references and resolvable sources):
test_pvebakery_check runs `pvebakery check` on each tree with the example site config. The other tests hold the trees to
what the validator doesn't: documentation-only addresses and MACs, node names, the fixture tree holding each example
unchanged, each README's file list. Needs PyYAML (python3-yaml), like pvebakery itself: without it this file fails,
never skips."""
import glob
import importlib
import ipaddress
import os
import re
import subprocess
import sys
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
# parentdefs directly, standard library only: tests/bakery.py would set its PVEBAKERY_* test environment, which
# test_pvebakery_check's `pvebakery check` must not inherit (it checks the example site config as it is)
sys.path.insert(0, os.path.join(REPO, "lib"))
parentdefs = importlib.import_module("pvebakery.parentdefs")
EXAMPLES = os.path.join(REPO, "examples")
# Every directory under examples/ holding a recipes/ folder (not secret-sources/, the wrappers)
EXAMPLE_TREES = tuple(sorted(n for n in os.listdir(EXAMPLES) if os.path.isdir(os.path.join(EXAMPLES, n, "recipes"))))
FIXTURE_TREE = os.path.join(HERE, "fixtures", "tree")
# The trees the skill's example requests lead to (examples/requests/README.md): each has the same guest, so they aren't
# in the fixture tree, which has room for one of a name
REQUESTS = os.path.join(EXAMPLES, "requests")
REQUEST_TREES = tuple(sorted(n for n in os.listdir(REQUESTS) if os.path.isdir(os.path.join(REQUESTS, n))))
TREES = {**{f"examples/{n}": os.path.join(EXAMPLES, n) for n in EXAMPLE_TREES},
         **{f"examples/requests/{n}": os.path.join(REQUESTS, n) for n in REQUEST_TREES},
         "tests/fixtures/tree": FIXTURE_TREE}
KINDS = ("components", "recipes", "infrastructure", "distribution", "pipelines", "launch-templates")
VERSIONED = ("components", "recipes")
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DOC_MAC = re.compile(r"00:00:5E:00:53:[0-9A-F]{2}")
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")]
NODES = {"node1", "node2"}
PARENTS = {n: p.kind for n, p in parentdefs.BUILTIN.items()}   # built-in parent → recipe kind
# The OS each built-in parent's name starts with, as the examples' READMEs name it; test_os_names_cover_every_parent
# keeps it in step with parentdefs.BUILTIN
OS_NAMES = {"debian-13": "Debian 13", "ubuntu-24.04": "Ubuntu 24.04", "ubuntu-26.04": "Ubuntu 26.04",
            "almalinux-10": "AlmaLinux 10", "rocky-10": "Rocky Linux 10", "alpine-3.25": "Alpine 3.25",
            "alpine-3.24": "Alpine 3.24"}


def load(root):
    """{kind: {name: doc}} or, for components and recipes, {kind: {name: {version: doc}}}."""
    tree = {}
    for kind in KINDS:
        tree[kind] = {}
        for path in sorted(glob.glob(os.path.join(root, kind, "*.yml")) + glob.glob(os.path.join(root, kind, "*",
                                                                                                "*.yml"))):
            rel = os.path.relpath(path, os.path.join(root, kind)).split(os.sep)
            with open(path, encoding="utf-8") as f:
                doc = yaml.safe_load(f)
            if kind in VERSIONED:
                tree[kind].setdefault(rel[0], {})[rel[1][:-4]] = doc
            else:
                tree[kind][rel[0][:-4]] = doc
    return tree


def walk(x):
    """Every scalar in a document."""
    if isinstance(x, dict):
        for v in x.values():
            yield from walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk(v)
    else:
        yield x


class Trees(unittest.TestCase):
    def test_every_document_is_named_as_its_file(self):
        for label, root in TREES.items():
            tree = load(root)
            self.assertTrue(tree["pipelines"], label)
            for kind in KINDS:
                for name, doc in tree[kind].items():
                    for version, d in (doc.items() if kind in VERSIONED else [(None, doc)]):
                        where = f"{label}/{kind}/{name}" + (f"/{version}" if version else "")
                        self.assertIsInstance(d, dict, where)
                        self.assertEqual(d.get("name"), name, where)
                        if version is not None:
                            self.assertRegex(version, SEMVER, where)
                        if kind == "recipes":
                            self.assertEqual(d.get("version"), version, where)

    def test_references_resolve(self):
        for label, root in TREES.items():
            t = load(root)
            built = {}
            for name, versions in t["recipes"].items():
                for v, r in versions.items():
                    self.assertEqual(PARENTS.get(r["parent"]), r["kind"], f"{label}: recipe {name}/{v}")
                    for c in r["components"]:
                        self.assertIn(str(c["version"]), t["components"].get(c["name"], {}),
                                      f"{label}: recipe {name}/{v} uses {c['name']}/{c['version']}")
            for name, p in t["pipelines"].items():
                rn, _, rv = p["recipe"].partition("/")
                self.assertIn(rv, t["recipes"].get(rn, {}), f"{label}: pipeline {name}")
                self.assertIn(p["infrastructure"], t["infrastructure"], f"{label}: pipeline {name}")
                self.assertIn(p["distribution"], t["distribution"], f"{label}: pipeline {name}")
                self.assertNotIn(rn, built, f"{label}: one pipeline per recipe")
                built[rn] = name
            for name, lt in t["launch-templates"].items():
                self.assertIn(lt["recipe"], built, f"{label}: launch template {name}: no pipeline builds its recipe")
                if lt.get("dispatcher"):
                    self.assertIn(lt["dispatcher"], t["launch-templates"], f"{label}: {name}")
                if lt.get("launchHook"):
                    hook = os.path.join(root, "launch-hooks", lt["launchHook"] + ".sh")
                    self.assertTrue(os.access(hook, os.X_OK), hook)
                    subprocess.run(["bash", "-n", hook], check=True)

    def test_vmids_are_the_examples_and_dont_collide(self):
        for label, root in TREES.items():
            t = load(root)
            ranges = [tuple(i["vmidRange"]) for i in t["infrastructure"].values()]
            seen = {}
            for name, lt in t["launch-templates"].items():
                ids = list(lt.get("vmids", [])) + [w["vmid"] for w in lt.get("workers", [])] \
                    + [v for row in lt.get("templates", []) for v in row["vmids"]]
                self.assertTrue(ids, f"{label}: {name}")
                for v in ids:
                    self.assertTrue(9000 <= v <= 9999, f"{label}: {name}: VMID {v} outside the examples' 9000s")
                    self.assertFalse(any(a <= v <= b for a, b in ranges), f"{label}: {name}: {v} in a build range")
                    self.assertNotIn(v, seen, f"{label}: {name}: VMID {v} is also {seen.get(v)}'s")
                    seen[v] = name

    def test_only_documentation_addresses_macs_and_names(self):
        for label, root in TREES.items():
            t = load(root)
            macs = set()
            for kind in KINDS:
                for name, doc in t[kind].items():
                    for x in walk(doc):
                        if not isinstance(x, str):
                            continue
                        for m in re.findall(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b", x):
                            self.assertRegex(m, DOC_MAC, f"{label}/{kind}/{name}: MAC {m}")
                            self.assertNotIn(m, macs, f"{label}/{kind}/{name}: MAC {m} twice")
                            macs.add(m)
                        for a in re.findall(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w])", x):
                            ip = ipaddress.ip_address(a)
                            self.assertTrue(ip.is_loopback or any(ip in n for n in DOC_NETS),
                                            f"{label}/{kind}/{name}: address {a}")
            for name, lt in t["launch-templates"].items():
                nodes = {lt.get("node")} | {w["node"] for w in lt.get("workers", [])} \
                    | {r["node"] for r in lt.get("templates", [])}
                self.assertLessEqual(nodes - {None}, NODES, f"{label}: {name}")
            for name, i in t["infrastructure"].items():
                self.assertEqual(i["node"], "runner", f"{label}: {name}")
                self.assertLessEqual({i.get("preferredNode", "node1")}, NODES, f"{label}: {name}")

    def test_an_ubuntu_vm_has_room_for_a_second_kernel(self):
        """A build's upgrade adds a kernel beside the cloud image's own when that one is behind: 4 GiB was too small
        (https://github.com/sethkor/pvebakery/issues/356)."""
        found = set()
        for f in glob.glob(os.path.join(EXAMPLES, "**", "recipes", "*", "*.yml"), recursive=True):
            with open(f, encoding="utf-8") as fh:
                r = yaml.safe_load(fh)
            if re.fullmatch(r"ubuntu-.*-cloudimg", r["parent"]):
                found.add(r["name"])
                self.assertGreaterEqual(r["rootDiskGiB"], 8, os.path.relpath(f, EXAMPLES))
        self.assertLessEqual({"hello-ubuntu", "hello-ubuntu26", "apache"}, found)

    def test_the_fixture_tree_holds_every_example_unchanged(self):
        """tests/fixtures/tree is the examples plus the cases tests need: an example changed in one place only would
        test something other than what ships."""
        for name in EXAMPLE_TREES:
            root = os.path.join(EXAMPLES, name)
            files = [os.path.relpath(p, root) for p in glob.glob(os.path.join(root, "**", "*.yml"), recursive=True)]
            self.assertTrue(files, name)
            for rel in files:
                with open(os.path.join(root, rel), "rb") as a, open(os.path.join(FIXTURE_TREE, rel), "rb") as b:
                    self.assertEqual(a.read(), b.read(), f"examples/{name}/{rel} differs from tests/fixtures/tree's")

    def test_example_trees_are_found(self):
        """EXAMPLE_TREES is read from examples/ (https://github.com/sethkor/pvebakery/issues/114): an empty or short
        list would skip the checks below rather than fail them."""
        self.assertLessEqual({"adguard-home",
                              "hello", "hello-ct", "github-actions-runner", "labgate", "labgate-gateway",
                              "claude-remote", "pve-nested", "home-assistant", "warm-pool",
                              "frigate", "pihole", "immich"}, set(EXAMPLE_TREES))

    def test_os_names_cover_every_parent(self):
        """Every built-in parent's name starts with exactly one OS_NAMES prefix, so a new parent's OS is named in the
        READMEs' check, and every prefix is some parent's (https://github.com/sethkor/pvebakery/issues/114)."""
        for name in PARENTS:
            self.assertEqual(len([p for p in OS_NAMES if name.startswith(p + "-")]), 1, name)
        for prefix in OS_NAMES:
            self.assertTrue(any(n.startswith(prefix + "-") for n in PARENTS), f"OS_NAMES' {prefix} names no parent")

    def test_each_examples_readme_lists_its_files(self):
        for name in EXAMPLE_TREES:
            root = os.path.join(EXAMPLES, name)
            with open(os.path.join(root, "README.md"), encoding="utf-8") as f:
                listed = set(re.findall(r"^\| `([^`]+\.(?:yml|sh))` \|", f.read(), re.MULTILINE))
            present = {os.path.relpath(p, root) for p in glob.glob(os.path.join(root, "**", "*.yml"), recursive=True)}
            present |= {os.path.relpath(p, root) for p in glob.glob(os.path.join(root, "launch-hooks", "*.sh"))}
            self.assertEqual(listed, present, f"examples/{name}/README.md's file table")

    def test_readmes_name_each_examples_kind_and_os(self):
        """examples/README.md's Kind column names its recipes' `kind:`, and its OS column and each example's own "OS:"
        line name exactly the OSes its recipes' parents are, so a reader picking an example isn't misled."""
        with open(os.path.join(EXAMPLES, "README.md"), encoding="utf-8") as f:
            index = f.read()
        for name in EXAMPLE_TREES:
            recipes = [doc for versions in load(os.path.join(EXAMPLES, name))["recipes"].values()
                       for doc in versions.values()]
            parents = {doc["parent"] for doc in recipes}
            want = {v for prefix, v in OS_NAMES.items() if any(p.startswith(prefix + "-") for p in parents)}
            row = re.search(rf"^\| \[{re.escape(name)}\]\({re.escape(name)}/\) \| ([^|]+) \| ([^|]+) \|", index,
                            re.MULTILINE)
            self.assertIsNotNone(row, f"examples/README.md has no row for {name}")
            kinds = set(re.findall(r"`kind: (\w+)`", row.group(1)))
            self.assertEqual(kinds, {doc["kind"] for doc in recipes}, f"examples/README.md's Kind for {name}")
            with open(os.path.join(EXAMPLES, name, "README.md"), encoding="utf-8") as f:
                line = re.search(r"^OS: (.+)$", f.read(), re.MULTILINE)
            self.assertIsNotNone(line, f"examples/{name}/README.md has no OS: line")
            for where, text in (("examples/README.md", row.group(2)), (f"examples/{name}/README.md", line.group(1))):
                self.assertEqual({v for v in OS_NAMES.values() if v in text}, want, f"{where}'s OS for {name}")


class Requests(unittest.TestCase):
    """examples/requests: that each tree says what its request asked for."""

    @staticmethod
    def tree(name):
        t = load(os.path.join(REQUESTS, name))
        return t["recipes"]["apache"], t["pipelines"]["apache"], t["launch-templates"]["apache"]

    def test_the_readme_lists_every_tree(self):
        with open(os.path.join(REQUESTS, "README.md"), encoding="utf-8") as f:
            rows = re.findall(r'^\| "[^|]+ \| \[([a-z-]+)\]\(\1/\) \|$', f.read(), re.MULTILINE)
        self.assertEqual(sorted(rows), sorted(REQUEST_TREES))
        self.assertEqual(set(rows), {"minimal", "sized", "static-address", "data-ha", "change"})

    def test_minimal(self):
        recipe, _, lt = self.tree("minimal")
        self.assertEqual((recipe["1.0.0"]["kind"], recipe["1.0.0"]["parent"]), ("vm", "ubuntu-26.04-server-cloudimg"))
        self.assertEqual((lt["refresh"], lt["network"]["address"]), ("two-slots", "dhcp"))

    def test_sized(self):
        recipe, _, lt = self.tree("sized")
        self.assertEqual(recipe["1.0.0"]["parent"], "ubuntu-26.04-server-cloudimg")
        self.assertEqual((lt["cores"], lt["memoryMiB"], lt["rootDiskGiB"], lt["node"], lt["network"]["vlan"]),
                         (4, 8192, 40, "node2", 20))
        self.assertLess(recipe["1.0.0"]["rootDiskGiB"], 40, "the guest's disk, not every build's")

    def test_static_address(self):
        recipe, _, lt = self.tree("static-address")
        self.assertEqual((recipe["1.0.0"]["kind"], lt["refresh"], lt["refreshWindow"]),
                         ("lxc", "same-identity", "02:00-04:00"))
        self.assertNotEqual(lt["network"]["address"], "dhcp")
        self.assertIn("gateway", lt["network"])

    def test_data_ha(self):
        recipe, pipeline, lt = self.tree("data-ha")
        self.assertEqual((recipe["1.0.0"]["kind"], pipeline["schedule"]["maxAgeDays"]), ("vm", 7))
        self.assertEqual(lt["dataVolume"], {"sizeGiB": 20, "mountPoint": "/srv/www"})
        self.assertEqual((lt["ha"], lt["replicate"]), (True, True))

    def test_change_adds_versions_and_edits_none(self):
        recipe, pipeline, lt = self.tree("change")
        before, after = (os.path.join(REQUESTS, n) for n in ("minimal", "change"))
        for kind in VERSIONED:
            files = glob.glob(os.path.join(before, kind, "*", "*.yml"))
            self.assertTrue(files, kind)
            for path in files:
                with open(path, "rb") as a, open(os.path.join(after, os.path.relpath(path, before)), "rb") as b:
                    self.assertEqual(a.read(), b.read(), f"{path}: an existing version edited")
        self.assertEqual(sorted(recipe), ["1.0.0", "1.1.0"])
        self.assertEqual(recipe["1.1.0"]["components"], [{"name": "apache", "version": "1.1.0"}])
        self.assertEqual((pipeline["recipe"], lt["memoryMiB"]), ("apache/1.1.0", 8192))


class Labgate(unittest.TestCase):
    def test_gateway_user_has_a_fixed_uid_before_install(self):
        """Both labgate components make their gateway user with a fixed UID and GID before labgate's install.sh runs,
        and check it: the data volume's files are owned by number, so an old image swapped back must agree
        (issue 86)."""
        for example, component in (("labgate", "labgate"), ("labgate-gateway", "labgate-gateway")):
            with open(os.path.join(EXAMPLES, example, "components", component, "1.0.0.yml"), encoding="utf-8") as f:
                doc = yaml.safe_load(f)
            phases = {p["name"]: p["steps"] for p in doc["phases"]}
            build = [s["name"] for s in phases["build"]]
            self.assertLess(build.index("User"), build.index("Install"), example)
            user = " ".join(phases["build"][build.index("User")]["inputs"]["commands"])
            self.assertIn("groupadd --system --gid 640 labgate", user, example)
            self.assertIn("useradd --system --uid 640 --gid labgate", user, example)
            validate = [c for s in phases["validate"] for c in s["inputs"]["commands"]]
            self.assertIn('test "$(id -u labgate):$(id -g labgate)" = 640:640', validate, example)

    def test_gateway_hook_imports_only_device_keys_as_the_gateway_user(self):
        """labgate-gateway's launch hook imports the guest's secrets directory as root with the gateway user's HOME,
        skips an empty one, and fails on a failed import; so its template's secrets are device keys alone (upper-case
        key names: the import refuses every file if one isn't a key), and the callers' keys come as a file."""
        root = os.path.join(EXAMPLES, "labgate-gateway")
        with open(os.path.join(root, "launch-hooks", "labgate-gateway.sh"), encoding="utf-8") as f:
            hook = f.read()
        self.assertIn("env HOME=/var/lib/labgate /usr/local/bin/labgate-api --import-keys \"$SECRETS\"", hook)
        self.assertIn('test -d "$1" && test -n "$(ls -A "$1")"', hook)
        self.assertIn("exit 1", hook)
        with open(os.path.join(root, "launch-templates", "labgate-gateway.yml"), encoding="utf-8") as f:
            lt = yaml.safe_load(f)
        self.assertEqual(lt["launchHook"], "labgate-gateway")
        self.assertTrue(lt["secrets"])
        for s in lt["secrets"]:
            self.assertRegex(s["as"], r"^[A-Z][A-Z0-9_]*$")
        self.assertEqual([x["path"] for x in lt["files"]], ["/etc/pvebakery/labgate-callers"])
        self.assertEqual(lt["dataVolume"]["mountPoint"], "/var/lib/labgate/.config/labgate")


class PvebakeryCheck(unittest.TestCase):
    def test_pvebakery_check(self):
        """`pvebakery --root <tree> check` passes on every tree, with the example site config."""
        cli = os.path.join(REPO, "bin", "pvebakery")
        for label, root in TREES.items():
            p = subprocess.run([sys.executable, cli, "--config", os.path.join(EXAMPLES, "pvebakery.yaml"), "--root",
                                root, "check"], capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(p.returncode, 0, f"{label}: {p.stdout}{p.stderr}")


if __name__ == "__main__":
    unittest.main()
