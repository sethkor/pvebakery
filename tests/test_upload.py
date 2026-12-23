"""A component's files uploaded into a build instance in chunks (pipeline.upload_files): the scripts run for real under
bash, COMPONENT_DIR in a temporary directory: chunks appended, the sha256 checked, the directory swapped in only
whole; a guest-agent call over Proxmox's input-data limit, or not ASCII, refused before it runs; and every
script pvebakery sends into an instance ASCII."""
import ast
import base64
import io
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import bakery
from bakery import pk


class ChunkedUpload(unittest.TestCase):
    class Inst:
        def __init__(self, corrupt=None, stop_at=None):
            self.calls, self.corrupt, self.stop_at = [], corrupt, stop_at

        def exec(self, script, timeout, step="exec"):
            self.calls.append(script)
            n = len(self.calls)
            if n == self.stop_at:   # the call never ran (a timed-out agent, the instance gone)
                return None, "", ""
            if n == self.corrupt:   # one base64 character changed in this chunk on its way in
                head, body = script.split("<<'", 1)
                k = body.index("\n") + 1
                body = body[:k] + ("B" if body[k] == "A" else "A") + body[k + 1:]
                script = head + "<<'" + body
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
            return r.returncode, r.stdout, r.stderr

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        bakery.patch(self, "COMPONENT_DIR", self.d)
        bakery.patch(self, "COMPONENT_CHUNK", 64)
        self.log = mock.Mock()

    def archive(self, **content):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as t:
            for name, text in content.items():
                data = text.encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
        return base64.b64encode(raw.getvalue()).decode()

    def old_copy(self):
        os.makedirs(os.path.join(self.d, "hello"))
        with open(os.path.join(self.d, "hello", "old"), "w", encoding="utf-8") as f:
            f.write("before\n")

    def tree(self):
        return sorted(os.path.relpath(os.path.join(p, f), self.d) for p, _, fs in os.walk(self.d) for f in fs)

    def test_one_chunk_is_one_call(self):
        pk.COMPONENT_CHUNK = 64 * 1024   # undone by the patch's stop
        inst = self.Inst()
        pk.upload_files(inst, "hello", self.archive(a="1\n"), self.log, "build-hello-files")
        self.assertEqual(len(inst.calls), 1)
        self.assertEqual(self.tree(), ["hello/a"], "unpacked, the staging gone")

    def test_several_chunks_make_the_whole_archive(self):
        self.old_copy()
        b64 = self.archive(a=os.urandom(300).hex(), b="2\n")
        inst = self.Inst()
        pk.upload_files(inst, "hello", b64, self.log, "build-hello-files")
        self.assertEqual(len(inst.calls), -(-len(b64) // 64))
        self.assertGreater(len(inst.calls), 3)
        self.assertEqual(self.tree(), ["hello/a", "hello/b"], "the earlier phase's copy replaced, the staging gone")
        with open(os.path.join(self.d, "hello", "b"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "2\n")
        self.assertTrue(all(len(c) <= 64 + 2048 for c in inst.calls), "each call carries one chunk")

    def test_a_corrupt_chunk_unpacks_nothing(self):
        self.old_copy()
        inst = self.Inst(corrupt=2)
        with self.assertRaises(pk.BuildFailed) as e:
            pk.upload_files(inst, "hello", self.archive(a=os.urandom(300).hex()), self.log, "build-hello-files")
        self.assertIn("sha256 mismatch", e.exception.detail)
        self.assertEqual(e.exception.stage, "build")
        self.assertEqual(self.tree(), ["hello/old"], "the old copy as it was, no staging, nothing half-written")

    def test_an_interrupted_upload_leaves_the_old_copy_and_no_staging(self):
        self.old_copy()
        inst = self.Inst(stop_at=2)
        with self.assertRaises(pk.BuildFailed) as e:
            pk.upload_files(inst, "hello", self.archive(a=os.urandom(300).hex()), self.log, "build-hello-files")
        self.assertIn("timed out at chunk 2 of", e.exception.detail)
        self.assertEqual(len(inst.calls), 3, "chunks 1 and 2, then the staging removed; no chunk after the failure")
        self.assertEqual(self.tree(), ["hello/old"])

    def test_a_stop_while_the_staging_is_removed_ends_the_run_once_its_gone(self):
        class Stopped(self.Inst):
            def exec(self, script, timeout, step="exec"):
                if len(self.calls) == 2:   # the removal, after chunk 2 failed
                    signal.raise_signal(signal.SIGTERM)
                return super().exec(script, timeout, step)

        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, pk.stopped))
        self.old_copy()
        with self.assertRaises(pk.BuildFailed) as e:
            pk.upload_files(Stopped(stop_at=2), "hello", self.archive(a=os.urandom(300).hex()), self.log,
                            "build-hello-files")
        self.assertEqual(e.exception.stage, "stopped")
        self.assertIn("And timed out at chunk 2 of", e.exception.detail)
        self.assertEqual(self.tree(), ["hello/old"], "the staging gone")

    def test_a_call_over_the_agent_limit_is_refused_before_it_runs(self):
        g = pk.Instance.__new__(pk.Instance)
        g.agent = mock.Mock()
        with self.assertRaises(pk.BuildFailed) as e:
            pk.Instance.exec(g, "x" * pk.AGENT_INPUT_MAX, 10, "build-hello-files")
        self.assertIn("over the agent's 65536", e.exception.detail)
        g.agent.assert_not_called()

    def test_a_non_ascii_script_is_refused_before_it_runs(self):
        # Proxmox's agent code dies on it ("Wide character in subroutine entry"): say which character and where
        g = pk.Instance.__new__(pk.Instance)
        g.agent = mock.Mock()
        with self.assertRaises(pk.BuildFailed) as e:
            pk.Instance.exec(g, "set -eu\n# a comment …\ntrue\n", 10, "test-cve-scan")
        self.assertIn("U+2026 on line 2", e.exception.detail)
        self.assertEqual(e.exception.stage, "test")
        g.agent.assert_not_called()

    def test_a_line_separator_is_refused_with_its_bash_line(self):
        # str.splitlines() would split at U+2028 and lose it; bash's lines are split at \n only
        g = pk.Instance.__new__(pk.Instance)
        g.agent = mock.Mock()
        with self.assertRaises(pk.BuildFailed) as e:
            pk.Instance.exec(g, "true\na\u2028b\n", 10, "build-hello")
        self.assertIn("U+2028 on line 2", e.exception.detail)
        g.agent.assert_not_called()

    def test_a_refused_cve_scan_is_unknown_not_a_build_failure(self):
        inst = mock.Mock()
        inst.exec.side_effect = pk.BuildFailed("test", "test-cve-scan", "non-ASCII character U+2026 on line 9")
        r = pk.cve_scan(inst, "ubuntu-24.04-server-cloudimg", mock.Mock())
        self.assertEqual(r["unknown"], "failed")
        self.assertIn("U+2026", r["error"])

    def test_a_cve_scan_over_the_agent_limit_is_unknown_not_a_build_failure(self):
        g = pk.Instance.__new__(pk.Instance)
        g.agent = mock.Mock()
        with mock.patch.dict(pk.CVE_SCANS, {"ubuntu-oval": ("x" * pk.AGENT_INPUT_MAX, None, "oscap")}):
            r = pk.cve_scan(g, "ubuntu-24.04-server-cloudimg", mock.Mock())
        self.assertEqual(r["unknown"], "failed")
        self.assertIn("over the agent's 65536", r["error"])
        g.agent.assert_not_called()

    def test_a_stop_during_the_cve_scan_still_ends_the_run(self):
        inst = mock.Mock()
        inst.exec.side_effect = pk.BuildFailed("stopped", "signal 15", "systemd stopped the run")
        with self.assertRaises(pk.BuildFailed) as e:
            pk.cve_scan(inst, "ubuntu-24.04-server-cloudimg", mock.Mock())
        self.assertEqual(e.exception.stage, "stopped")


class ScriptsAreAscii(unittest.TestCase):
    """Every script pvebakery itself sends into an instance is ASCII, so none is refused in a VM (Instance.exec): the
    module-level ones, the ones built from them, and every multi-line literal in its source, which covers the scripts
    built inside functions (Guest.mount_data, upload_files)."""

    def test_every_multi_line_literal_is_ascii(self):
        # Read with ast, not tokenize: the parser joins adjacent literals into one string (a script written as
        # "...\n" "...\n" pieces), and an f-string is one node on 3.11 and 3.12+ alike. A literal with a newline is a
        # script or a piece of one; docstrings are skipped, and messages (one line) may use any text.
        seen = 0
        for m in pk._modules:
            with open(m.__file__, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            skip = set()
            for n in ast.walk(tree):
                body = getattr(n, "body", None)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body \
                        and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    skip.add(id(body[0].value))   # a docstring
                if isinstance(n, ast.JoinedStr):
                    skip.update(id(v) for v in n.values)   # an f-string's parts: checked with it
            for n in ast.walk(tree):
                if id(n) in skip:
                    continue
                if isinstance(n, ast.Constant) and isinstance(n.value, str):
                    text = n.value
                elif isinstance(n, ast.JoinedStr):
                    text = "".join(v.value for v in n.values if isinstance(v, ast.Constant))
                else:
                    continue
                if "\n" in text:
                    seen += 1
                    with self.subTest(f"{m.__name__}:{n.lineno}"):
                        self.assertTrue(text.isascii(), f"non-ASCII: {[c for c in text if not c.isascii()][:3]}")
        self.assertGreater(seen, 50, "the sweep sees the scripts")

    def test_every_module_level_script_is_ascii(self):
        # A module-level string of more than one line is a script, or part of one (OVAL_EXTRACT inside OVAL_SCAN)
        found = {}
        for m in pk._modules:
            for k, v in vars(m).items():
                if not k.startswith("__") and isinstance(v, str) and "\n" in v:
                    found[f"{m.__name__}.{k}"] = v
        for name in ("integrity.OVAL_SCAN", "integrity.OVAL_EXTRACT", "integrity.CVE_SCAN", "integrity.NO_UPDATES",
                     "integrity.NO_UPDATES_UBUNTU", "integrity.KEEP_AUTO_UPDATES", "integrity.PURGE_SNAPD",
                     "integrity.OWNED_CHECK",
                     "integrity.PACKAGE_LIST", "instance.SEAL", "instance.UPGRADE", "instance.SEAL_LXC",
                     "instance.CT_READY", "integrity.ALMA_OVAL_SCAN", "integrity.NO_UPDATES_DNF",
                     "integrity.TEST_HOLD_DNF", "integrity.OWNED_CHECK_RPM", "integrity.RPM_PACKAGE_LIST",
                     "instance.SEAL_DNF", "instance.SEAL_LXC_DNF", "instance.UPGRADE_DNF", "instance.APK_BOOTSTRAP",
                     "instance.UPGRADE_APK", "instance.KERNEL_BOOTS_APK", "instance.KERNEL_BOOTS_DEB",
                     "instance.OLD_KERNELS_DEB", "instance.SEAL_APK", "instance.SEAL_LXC_APK",
                     "integrity.OWNED_CHECK_APK", "integrity.APK_PACKAGE_LIST", "integrity.NO_UPDATES_APK",
                     "integrity.TEST_HOLD_APK"):
            self.assertIn("pvebakery." + name, found, "the sweep sees it")
        for name, v in found.items():
            with self.subTest(name):
                self.assertTrue(v.isascii(), f"non-ASCII in {name}: {[c for c in v if not c.isascii()][:3]}")

    def test_built_scripts_are_ascii(self):
        scripts = {"baseline": pk.baseline_script()}
        scripts.update({f"cve scan {n}": s for n, (s, _, _) in pk.CVE_SCANS.items()})
        for p in pk.BUILTIN:
            scripts[f"no updates {p}"] = pk.no_updates(p, {})
        for name, v in scripts.items():
            with self.subTest(name):
                self.assertTrue(v.isascii(), f"non-ASCII in {name}: {[c for c in v if not c.isascii()][:3]}")
