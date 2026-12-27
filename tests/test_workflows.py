"""Every GitHub Actions workflow parses as YAML, with triggers and jobs. GitHub can't run a workflow it can't parse,
and says so only as a failed run with no jobs on every push ("a workflow file issue"), whatever the file's triggers:
release.yml did that from a step name with a colon in it, unnoticed until a release would have failed. And
.gitattributes marks nothing export-ignore, which would hide the workflows from OpenSSF Scorecard."""
import glob
import os
import subprocess
import tempfile
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOWS = sorted(glob.glob(os.path.join(os.path.dirname(HERE), ".github", "workflows", "*.y*ml")))


class Workflows(unittest.TestCase):
    def test_there_are_workflows(self):
        names = [os.path.basename(f) for f in WORKFLOWS]
        for want in ("ci.yml", "release.yml"):
            self.assertIn(want, names)

    def test_each_parses_with_triggers_and_jobs(self):
        for f in WORKFLOWS:
            with self.subTest(os.path.basename(f)):
                with open(f, encoding="utf-8") as fh:
                    doc = yaml.safe_load(fh)   # a parse error fails here, with the line and column
                self.assertIsInstance(doc, dict)
                # YAML 1.1 (PyYAML) reads the key `on` as true; GitHub reads it as "on"
                self.assertTrue("on" in doc or True in doc, "no triggers")
                self.assertIsInstance(doc.get("jobs"), dict, "no jobs")
                for job, spec in doc["jobs"].items():
                    for i, step in enumerate(spec.get("steps", [])):
                        self.assertIsInstance(step, dict, f"{job} step {i}")
                        if "name" in step:
                            self.assertIsInstance(step["name"], str, f"{job} step {i}'s name")

    def test_nothing_is_export_ignore(self):
        # GitHub's tarball of the repository honours export-ignore, and OpenSSF Scorecard reads the repository
        # through it: an ignored .github hides every workflow from it. release.yml leaves files out itself
        with open(os.path.join(os.path.dirname(HERE), ".gitattributes"), encoding="utf-8") as fh:
            rules = [line for line in fh if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual([line for line in rules if "export-ignore" in line], [])

    def test_the_release_tarball_leaves_ci_tests_and_dev_files_out(self):
        # With nothing export-ignore, release.yml's git archive pathspecs are all that keep these out of the tarball
        with open(os.path.join(os.path.dirname(HERE), ".github", "workflows", "release.yml"), encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        archive = [s["run"] for s in doc["jobs"]["build"]["steps"] if "git archive" in s.get("run", "")]
        self.assertEqual(len(archive), 1, "one build step runs git archive")
        for path in (".github", "tests", ".gitattributes", ".gitignore", "requirements-dev.txt", "ruff.toml"):
            with self.subTest(path):
                self.assertIn(f"':(exclude){path}'", archive[0])

    def test_a_release_is_run_by_hand_by_its_actor_after_the_checks(self):
        # Only Run workflow starts a release (a tag push would carry refs/tags/… in its provenance, which the pinned
        # check refuses), the owner check reads who pressed it (triggering_actor, not the actor of an earlier run it
        # re-runs), and the checks (ci.yml) run again on the commit before anything is built
        path = os.path.join(os.path.dirname(HERE), ".github", "workflows", "release.yml")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        doc = yaml.safe_load(text)
        on = doc.get("on", doc.get(True))   # PyYAML reads the key `on` as true
        self.assertIsInstance(on, dict)
        self.assertIn("workflow_dispatch", on)
        self.assertNotIn("push", on)
        self.assertIn("${{ github.triggering_actor }}", text)
        self.assertIn(doc["jobs"]["checks"].get("uses"), ("$/.github/workflows/ci.yml", "./.github/workflows/ci.yml"))
        self.assertIn("checks", doc["jobs"]["build"].get("needs", []), "nothing is built before the checks pass")

    def run_step(self, run, d, stub, says, **env):
        """Runs a step's script as GitHub does (bash -e) in <d>, with a stand-in <stub> first on PATH."""
        bindir = os.path.join(d, ".stub")
        os.makedirs(bindir, exist_ok=True)
        with open(os.path.join(bindir, stub), "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\n{says}\n")
        os.chmod(os.path.join(bindir, stub), 0o755)
        r = subprocess.run(["bash", "-e", "-c", run], cwd=d, capture_output=True, text=True, check=False,
                           env=os.environ | {"PATH": bindir + os.pathsep + os.environ["PATH"]} | env)
        return r.returncode, r.stdout + r.stderr

    def test_a_tag_moved_since_it_was_checked_isnt_released(self):
        # The checks and the build take minutes, and "Re-run failed jobs" runs publish alone days later: publish asks
        # GitHub whether the tag is still the very object the version job verified
        path = os.path.join(os.path.dirname(HERE), ".github", "workflows", "release.yml")
        with open(path, encoding="utf-8") as fh:
            jobs = yaml.safe_load(fh)["jobs"]
        runs = [s.get("run", "") for s in jobs["publish"]["steps"]]
        attest = next(i for i, s in enumerate(jobs["publish"]["steps"]) if "attest-build" in s.get("uses", ""))
        checks = [r for r in runs[:attest] if "git/ref/tags/$TAG" in r]
        self.assertEqual(len(checks), 1, "one publish step reads the tag again before anything is made public")
        self.assertIn("object", jobs["version"]["outputs"])
        env = {"TAG": "v0.1.0", "GH_REPO": "o/r", "VERIFIED": "a" * 40}
        for says, want in (("echo " + "a" * 40, 0), ("echo " + "b" * 40, 1), ("exit 1", 1), ("true", 1)):
            with self.subTest(says=says), tempfile.TemporaryDirectory() as d:
                code, out = self.run_step(checks[0], d, "gh", says, **env)
                self.assertEqual(code, want, out)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.run_step(checks[0], d, "gh", "true", **env | {"VERIFIED": ""})[0], 1)

    def test_shellcheck_reads_scripts_without_the_sh_suffix_too(self):
        path = os.path.join(os.path.dirname(HERE), ".github", "workflows", "ci.yml")
        with open(path, encoding="utf-8") as fh:
            steps = yaml.safe_load(fh)["jobs"]["shellcheck"]["steps"]
        run = next(s["run"] for s in steps if "shellcheck" in s.get("run", ""))
        files = {"a.sh": "echo a\n", "lib/check": "#!/bin/sh\ntrue\n", "lib/run it": "#!/usr/bin/env bash\ntrue\n",
                 "lib/py": "#!/usr/bin/env python3\n", "README": "see\n#!/bin/sh\n", "empty": "",
                 "one": "#!/bin/bash -e", "crlf": "#!/bin/sh\r\n"}
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
                with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            for c in (["init", "-q"], ["add", "--", *files]):
                subprocess.run(["git", "-C", d, *c], check=True, capture_output=True)
            code, out = self.run_step(run, d, "shellcheck", 'for a; do echo "checked: $a"; done')
        self.assertEqual(code, 0, out)
        got = sorted(line.removeprefix("checked: ") for line in out.splitlines() if line.startswith("checked: "))
        self.assertEqual([g for g in got if g != "--version"], ["a.sh", "crlf", "lib/check", "lib/run it", "one"])

    def test_the_documented_scan_commands_use_the_allowlist(self):
        # Without the allowlist the scan finds the release key's public half, so the command as written always failed
        root = os.path.dirname(HERE)
        scan = "tools/scan-site-data.sh --history --allow tools/site-data-allow"
        for name, command in (
                ("CONTRIBUTING.md", f"`{scan} .`"),
                (os.path.join(".github", "pull_request_template.md"), f"`{scan} .`"),
                (os.path.join("tools", "denylist.example"), f"#   {scan} --denylist ~/.config/pvebakery/denylist .\n")):
            with self.subTest(name), open(os.path.join(root, name), encoding="utf-8") as fh:
                self.assertIn(command, fh.read())

    def test_the_site_data_scan_runs_mains_scanner_and_allowlist(self):
        # A pull request that weakens tools/scan_site_data.py or adds to tools/site-data-allow can't pass its own scan:
        # CI runs main's copies, as the pre-push hook does, and never falls back to the checkout's scanner
        path = os.path.join(os.path.dirname(HERE), ".github", "workflows", "ci.yml")
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        run = "\n".join(s.get("run", "") for s in doc["jobs"]["site-data"]["steps"])
        self.assertIn("git show origin/main:tools/scan_site_data.py", run)
        self.assertIn("git show origin/main:tools/site-data-allow", run)
        self.assertIn('python3 -I "$RUNNER_TEMP/scan_site_data.py" --history', run)
        self.assertNotIn("tools/scan-site-data.sh", run)
        self.assertEqual(run.count("tools/scan_site_data.py"), 1, "main's copy only: no fallback to the checkout's")

    def test_fuzzing_runs_weekly_and_by_hand_only(self):
        # Never on pull requests or pushes (a finding's input would land in a PR's public log, and PR checks stay
        # fast), on GitHub's runners, its dependencies pinned by hash
        path = os.path.join(os.path.dirname(HERE), ".github", "workflows", "fuzz.yml")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        doc = yaml.safe_load(text)
        on = doc.get("on", doc.get(True))   # PyYAML reads the key `on` as true
        self.assertEqual(sorted(on), ["schedule", "workflow_dispatch"])
        self.assertEqual(doc["jobs"]["fuzz"]["runs-on"], "ubuntu-latest")
        self.assertIn("--require-hashes -r tests/fuzz/requirements.txt", text)


if __name__ == "__main__":
    unittest.main()
