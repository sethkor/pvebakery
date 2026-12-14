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


if __name__ == "__main__":
    unittest.main()
