"""What pvebakery reads back from build instances and guests is bounded: their output (pk.run_capped, used for
pct exec) and a baseline's decompressed size (pk.gunzip_capped). Neither is trusted, and neither may fill the
runner's memory."""
import gzip
import subprocess
import sys
import unittest
from unittest import mock

from bakery import pk

procs = []
real_popen = subprocess.Popen


class RunCapped(unittest.TestCase):
    def run_py(self, code, limit=1 << 20, timeout=30, input=""):
        return pk.run_capped([sys.executable, "-c", code], input, timeout, limit)

    def test_like_subprocess_run_under_the_limit(self):
        p = self.run_py("import sys; d = sys.stdin.read(); print(d.upper()); print('e', file=sys.stderr); sys.exit(3)",
                        input="hello")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (3, "HELLO\n", "e\n"))

    def test_output_over_the_limit_is_cut_and_the_command_killed(self):
        p = self.run_py("import sys\nwhile True: sys.stdout.write('x' * 65536)", limit=1 << 20)
        self.assertEqual(p.returncode, -9)
        self.assertLessEqual(len(p.stdout), 1 << 20)
        self.assertIn(f"output over {1 << 20} bytes: cut off", p.stderr)

    def test_stderr_counts_too(self):
        p = self.run_py("import sys\nwhile True: sys.stderr.write('y' * 65536)", limit=1 << 20)
        self.assertEqual(p.returncode, -9)
        self.assertIn("cut off", p.stderr)

    def test_a_timeout_raises_with_what_it_had(self):
        with self.assertRaises(subprocess.TimeoutExpired) as e:
            self.run_py("import sys, time; print('started', flush=True); time.sleep(60)", timeout=2)
        self.assertEqual(e.exception.stdout, b"started\n")

    def test_a_command_that_closes_its_output_but_runs_on_is_killed(self):
        code = "import os, sys, time; os.close(1); os.close(2); time.sleep(60)"
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_py(code, timeout=2)

    def test_an_exception_mid_read_kills_the_command(self):
        started = []
        real = pk.selectors.DefaultSelector

        class Interrupted(real):   # the first select raises, as a stop's signal handler would
            def select(self, timeout=None):
                started.append(1)
                raise KeyboardInterrupt
        with mock.patch.object(pk.selectors, "DefaultSelector", Interrupted), mock.patch.object(
                pk.subprocess, "Popen", side_effect=lambda *a, **kw: procs.append(real_popen(*a, **kw)) or procs[-1]):
            with self.assertRaises(KeyboardInterrupt):
                self.run_py("import time; time.sleep(60)")
        self.assertEqual(started, [1])
        self.assertIsNotNone(procs[-1].poll(), "killed, not left running")

    def test_input_that_cant_be_encoded_runs_nothing(self):
        with self.assertRaises(UnicodeEncodeError):   # not an empty script that "passes"
            self.run_py("import sys; sys.exit(0)", input="\ud800")

    def test_a_command_that_ignores_its_input(self):
        p = self.run_py("print('ok')", input="z" * (1 << 20))   # a closed stdin isn't an error
        self.assertEqual((p.returncode, p.stdout), (0, "ok\n"))


class GunzipCapped(unittest.TestCase):
    def test_a_whole_stream(self):
        self.assertEqual(pk.gunzip_capped(gzip.compress(b"a\nb\n")), b"a\nb\n")

    def test_a_bomb_is_refused(self):
        bomb = gzip.compress(b"\0" * (8 << 20))   # about 8 KiB that decompresses to 8 MiB
        with self.assertRaisesRegex(ValueError, "over 1048576 bytes"):
            pk.gunzip_capped(bomb, limit=1 << 20)

    def test_not_gzip_is_an_oserror_as_gzip_decompress_raised(self):
        with self.assertRaises(OSError):   # record_baseline turns it into BuildFailed (build, baseline)
            pk.gunzip_capped(b"not gzip at all")

    def test_a_cut_stream_is_refused(self):
        with self.assertRaises(EOFError):
            pk.gunzip_capped(gzip.compress(b"x" * 1000)[:-10])


if __name__ == "__main__":
    unittest.main()
