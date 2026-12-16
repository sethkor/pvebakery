"""Every GitHub Actions workflow parses as YAML, with triggers and jobs. GitHub can't run a workflow it can't parse,
and says so only as a failed run with no jobs on every push ("a workflow file issue"), whatever the file's triggers:
release.yml did that from a step name with a colon in it, unnoticed until a release would have failed. And
.gitattributes marks nothing export-ignore, which would hide the workflows from OpenSSF Scorecard."""
import glob
import os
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
