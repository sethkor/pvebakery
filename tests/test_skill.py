"""The agent skill (skills/pvebakery/SKILL.md) against the code, so the page can't drift from what pvebakery takes:
its header and the Claude Code marketplace file that points at it, the tree's directories, the parents, the actions,
the commands and options it names, its links into this repository's docs, and its small tree, which must pass
`pvebakery check` as written. Needs PyYAML (python3-yaml), like pvebakery itself: without it this file fails, never
skips."""
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
# The modules directly, as test_examples does: tests/bakery.py would set its PVEBAKERY_* test environment, which the
# `pvebakery check` below must not inherit
sys.path.insert(0, os.path.join(REPO, "lib"))
config = importlib.import_module("pvebakery.config")
parentdefs = importlib.import_module("pvebakery.parentdefs")
schema = importlib.import_module("pvebakery.schema")
CLI = os.path.join(REPO, "bin", "pvebakery")
SKILL_DIR = os.path.join(REPO, "skills", "pvebakery")
BLOB = "https://github.com/sethkor/pvebakery/blob/main/"
TREE_URL = "https://github.com/sethkor/pvebakery/tree/main/"
STRATEGIES = ("two-slots", "same-identity", "warm-pool", "template")


def slug(heading):
    """A Markdown heading's anchor, as GitHub makes it."""
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def prose(text):
    """<text> without its fenced code blocks."""
    return re.sub(r"^```.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)


def anchors(text):
    return {slug(h) for h in re.findall(r"^#+ (.+)$", prose(text), re.MULTILINE)}


def cli_help(*args):
    p = subprocess.run([sys.executable, CLI, *args, "--help"], capture_output=True, text=True, timeout=60, check=False)
    if p.returncode:
        raise AssertionError(f"pvebakery {' '.join(args)} --help: {p.stderr}")
    return p.stdout


class Skill(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(SKILL_DIR, "SKILL.md"), encoding="utf-8") as fh:
            cls.text = fh.read()
        cls.body = cls.text.split("\n---\n", 1)[1]
        cls.spans = re.findall(r"`([^`\n]+)`", prose(cls.body))
        cls.commands = sorted({s for s in cls.spans if s.startswith("pvebakery ")})

    def test_header(self):
        """What the Agent Skills format asks for (https://agentskills.io/specification): a name that is the folder's,
        and a one-line description of at most 1024 characters."""
        head = re.fullmatch(r"---\nname: (\S+)\ndescription: ([^\n]+)\n---\n.*", self.text, re.DOTALL)
        self.assertIsNotNone(head, "a header of name and description, each on one line")
        self.assertEqual(head[1], os.path.basename(SKILL_DIR))
        self.assertRegex(head[1], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertLessEqual(len(head[2]), 1024)
        # And as YAML it reads the same: a ": " in the description would make it a mapping, or an error
        front = yaml.safe_load(self.text.split("\n---\n", 1)[0][4:])
        self.assertEqual(front, {"name": head[1], "description": head[2]})

    def test_marketplace_points_at_the_skill(self):
        with open(os.path.join(REPO, ".claude-plugin", "marketplace.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["name"], "pvebakery")
        self.assertEqual([p["name"] for p in doc["plugins"]], ["pvebakery"])
        plugin = doc["plugins"][0]
        self.assertTrue(plugin["source"].startswith("./"), "a path inside this repository")
        self.assertTrue(os.path.samefile(os.path.join(REPO, plugin["source"]), SKILL_DIR))
        self.assertEqual(plugin["license"], "Apache-2.0")
        # Claude Code's plugins reference: "A plugin with SKILL.md at its root, no skills/, and no skills key loads as a
        # single skill." So the entry lists no skills, the folder has no plugin.json and no skills/ (the next test),
        # and the plugin's name is this entry's
        self.assertNotIn("skills", plugin)
        self.assertNotIn("strict", plugin)

    def test_the_folder_is_the_page_alone(self):
        # The marketplace copies this folder and nothing beside it, so the page can't lean on another file here
        self.assertEqual(os.listdir(SKILL_DIR), ["SKILL.md"])
        self.assertEqual(re.findall(r"\]\((?!https://|#)[^)]*\)", self.text), [], "links are full URLs or in-page")

    def test_tree_directories(self):
        named = re.findall(r"^\| `([a-z-]+)/[^`]*` \|", self.body, re.MULTILINE)
        self.assertEqual(named, list(schema.TREE_DIRS))

    def test_parents(self):
        rows = re.findall(r"^\| [A-Z][A-Za-z0-9. ]+ \| `([a-z0-9.-]+)` \| `([a-z0-9.-]+)` \|$", self.body, re.MULTILINE)
        named = {p: kind for vm, lxc in rows for p, kind in ((vm, "vm"), (lxc, "lxc"))}
        self.assertEqual(named, {n: p.kind for n, p in parentdefs.BUILTIN.items()})
        # None named anywhere else that the table lacks (the small tree's, say)
        like = re.compile(r"\b[a-z]+-[0-9.]+-(?:genericcloud|server-cloudimg|cloudinit|standard)\b")
        self.assertLessEqual(set(like.findall(self.text)), set(named))

    def test_actions_and_phases(self):
        line = next(ln for ln in self.body.split("\n\n") if ln.startswith("**Components.**"))
        self.assertEqual({s for s in re.findall(r"`([A-Za-z]+)`", line) if s[0].isupper()}, set(config.ACTIONS))
        self.assertEqual(re.findall(r"`([a-z]+)`", line), list(config.PHASES))

    def test_refresh_strategies(self):
        rows = re.findall(r"^\| `([a-z-]+)` \| [^|]+ \| [^|]+ \|$", self.body, re.MULTILINE)
        self.assertEqual(rows, ["refresh", *STRATEGIES], "the table's heading, then a row each")
        # The code has no list of them to compare with: they're the ones the fixture tree, which has a launch template
        # of every kind and passes check (test_examples), uses
        fixtures = os.path.join(HERE, "fixtures", "tree", "launch-templates")
        used = set()
        for f in os.listdir(fixtures):
            with open(os.path.join(fixtures, f), encoding="utf-8") as fh:
                used.add(yaml.safe_load(fh)["refresh"])
        self.assertEqual(used, set(STRATEGIES))

    def test_keys_it_names_are_in_the_reference(self):
        # A camelCase word in code is a key of the tree: each is one docs/tree.md has a row or a section for
        with open(os.path.join(REPO, "docs", "tree.md"), encoding="utf-8") as fh:
            tree_md = fh.read()
        keys = {w for s in self.spans for w in re.findall(r"\b[a-z]+[A-Z][A-Za-z]*\b", s)}
        self.assertIn("expectsSecrets", keys)
        for k in sorted(keys):
            with self.subTest(k):
                self.assertRegex(tree_md, rf"(?m)^\| `(?:[A-Za-z\[\].]+\.)?{k}[`.]")

    def key_map(self):
        """The word-to-key map's (file, key) pairs: the code in the last column's first sentence, without brackets
        (which hold a value or a unit) and strategies' names."""
        table = self.body.split("| The user says | File | Keys |\n|---|---|---|\n", 1)[1].split("\n\n", 1)[0]
        out = []
        for line in table.splitlines():
            _, _, kind, cell, _ = line.split("|")
            first = re.sub(r"\([^)]*\)", "", re.split(r"\. ", cell)[0])
            out += [(kind.strip(), k) for k in re.findall(r"`([^`]+)`", first) if k not in STRATEGIES]
        return out

    def test_the_maps_keys_are_in_the_schema(self):
        """Each key the map names, set in its file of the first request's tree, isn't an unknown key to
        `pvebakery check`. The same key misspelt is, so check did look at that mapping."""
        pairs = self.key_map()
        self.assertLessEqual({("recipe", "parent"), ("launch template", "network.vlan"), ("launch template", "ha"),
                              ("launch template", "dataVolume.sizeGiB"), ("pipeline", "schedule.maxAgeDays"),
                              ("infrastructure", "memoryMiB")}, set(pairs))
        files = {"component": "components/apache/1.0.0.yml", "recipe": "recipes/apache/1.0.0.yml",
                 "infrastructure": "infrastructure/default.yml", "distribution": "distribution/every-node.yml",
                 "pipeline": "pipelines/apache.yml", "launch template": "launch-templates/apache.yml"}

        def unknown(kind, key):
            with tempfile.TemporaryDirectory() as d:
                root = os.path.join(d, "tree")
                shutil.copytree(os.path.join(REPO, "examples", "requests", "minimal"), root)
                path = os.path.join(root, files[kind])
                with open(path, encoding="utf-8") as fh:
                    doc = yaml.safe_load(fh)
                *parents, leaf = key.split(".")
                at = doc
                for p in parents:
                    at = at.setdefault(p, {})
                at.setdefault(leaf, "x")
                with open(path, "w", encoding="utf-8") as fh:
                    yaml.safe_dump(doc, fh)
                p = subprocess.run([sys.executable, CLI, "--config", os.path.join(REPO, "examples", "pvebakery.yaml"),
                                    "--root", root, "check"], capture_output=True, text=True, timeout=120, check=False)
                return re.findall(r"unknown key ([^\n]+)", p.stdout + p.stderr)

        for kind, key in pairs:
            with self.subTest(f"{kind}: {key}"):
                self.assertEqual(unknown(kind, key), [])
                self.assertIn(key.rsplit(".", maxsplit=1)[-1] + "Zz", " ".join(unknown(kind, key + "Zz")))

    def test_the_rest_of_the_keys_are_one_link_away(self):
        # A key the map leaves out is reached by its table in docs/tree.md: the skill links to each kind of file's
        for section in ("components", "recipes", "infrastructure", "distribution", "pipelines", "launch-templates"):
            self.assertIn(f"]({BLOB}docs/tree.md#{section})", self.body)

    def test_it_links_to_every_request(self):
        requests = os.path.join(REPO, "examples", "requests")
        for name in sorted(os.listdir(requests)):
            if os.path.isdir(os.path.join(requests, name)):
                self.assertIn(f"]({TREE_URL}examples/requests/{name})", self.body)
        self.assertIn(f"]({BLOB}examples/requests/README.md#two-slots-and-a-static-address)", self.body)

    def test_commands_and_options_exist(self):
        top = cli_help()
        subcommands = set(re.search(r"\{([a-z,-]+)\}", top)[1].split(","))
        self.assertTrue(self.commands)
        for line in self.commands:
            with self.subTest(line):
                words = line.split()[1:]
                opts = [w for w in words if w.startswith("--")]
                first = next((w for w in words if not w.startswith("--") and not w.isupper()), None)
                self.assertIn(first, subcommands)
                # --config and --root are pvebakery's own and come before the subcommand; the rest are the subcommand's
                before = words[:words.index(first)]
                sub = cli_help(first)
                for o in opts:
                    self.assertRegex(top if o in before else sub, rf"(?m)^\s+{o}\b")
                    self.assertEqual(o in before, o in ("--config", "--root"), f"{o}: on the wrong side of {first}")
                if "--config" in opts:
                    self.assertEqual(words[0], "--config", "--config is read at start: only as the first argument")

    def test_links_into_this_repository(self):
        links = re.findall(r"\]\((https://github\.com/sethkor/pvebakery/[^)]*)\)", self.text)
        self.assertTrue(any(u.startswith(BLOB) for u in links))
        for url in links:
            with self.subTest(url):
                if url.startswith(BLOB):
                    path, _, anchor = url[len(BLOB):].partition("#")
                    with open(os.path.join(REPO, path), encoding="utf-8") as fh:
                        doc = fh.read()
                    if anchor:
                        self.assertIn(anchor, anchors(doc))
                elif url.startswith(TREE_URL):
                    self.assertTrue(os.path.isdir(os.path.join(REPO, url[len(TREE_URL):])))
                else:
                    self.assertEqual(url, "https://github.com/sethkor/pvebakery/issues/new/choose")
        for anchor in re.findall(r"\]\(#([^)]*)\)", self.text):
            self.assertIn(anchor, anchors(self.body))

    def test_the_small_tree_passes_check(self):
        """Each yaml block starts with a comment naming its file; together they're a tree `pvebakery check` takes, with
        no site config beyond the example one."""
        blocks = re.findall(r"^```yaml\n# (\S+)\n(.*?)^```$", self.body, re.MULTILINE | re.DOTALL)
        fences = re.findall(r"^```yaml$", self.body, re.MULTILINE)
        self.assertEqual(len(blocks), len(fences), "every yaml block names its file")
        self.assertEqual({p.split("/")[0] for p, _ in blocks}, set(schema.TREE_DIRS) - {"launch-hooks"})
        self.assertEqual(len(blocks), 6, "the page says six files")
        self.assertIn("Six files that pass `check`", self.body)
        with tempfile.TemporaryDirectory() as root:
            for path, text in blocks:
                os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
                with open(os.path.join(root, path), "w", encoding="utf-8") as fh:
                    fh.write(text)
            p = subprocess.run([sys.executable, CLI, "--config", os.path.join(REPO, "examples", "pvebakery.yaml"),
                                "--root", root, "check"], capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(p.stderr, "", "not a warning either")
            self.assertIn("1 components, 1 recipes, 1 infrastructure, 1 distribution, 1 pipelines, 1 launch-templates",
                          p.stdout)
            # And it's check that holds the page to the code: a key the code doesn't know fails it
            with open(os.path.join(root, blocks[-1][0]), "a", encoding="utf-8") as fh:
                fh.write("notAKey: true\n")
            p = subprocess.run([sys.executable, CLI, "--config", os.path.join(REPO, "examples", "pvebakery.yaml"),
                                "--root", root, "check"], capture_output=True, text=True, timeout=120, check=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("notAKey", p.stdout + p.stderr)

    def test_the_default_secrets_paths(self):
        # The shipped defaults, not what a site config on this machine may have set
        self.assertIn(f"`{config.CONFIG['guest.config_dir'][0]}/secrets/`", self.body)
        self.assertIn(f"`{config.CONFIG['guest.test_secrets_dir'][0]}/`", self.body)
        self.assertIn(f"`{os.path.dirname(config.CONFIG['naming.component_dir'][0])}`", self.body)

    def test_the_readme_says_how_to_install_it(self):
        with open(os.path.join(REPO, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("/plugin marketplace add sethkor/pvebakery", readme)
        self.assertIn("/plugin install pvebakery@pvebakery", readme)
        self.assertIn("(skills/pvebakery/SKILL.md)", readme)


if __name__ == "__main__":
    unittest.main()
