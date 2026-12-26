"""examples/claude-remote's idle check (claude-remote-idle.sh) under bash, with fake systemctl, ps and
find and its home in a temporary directory: when a refresh would cut something off, and when it wouldn't."""
import os
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "examples", "claude-remote", "components", "claude-remote", "1.0.0",
                      "claude-remote-idle.sh")
DAY = 86400
# pid, ppid, seconds since it started, name: the server (100) with the session it made as it started (101)
SERVER = [(1, 0, 9 * DAY, "systemd"), (100, 1, 6 * DAY, "claude"), (101, 100, 6 * DAY - 4, "claude")]


class Idle(unittest.TestCase):
    def idle(self, procs, pid="100", log_age=None, ps_exit=0, ctl_exit=0, find_exit=None, folder=True,
             files=(), find_prints=""):
        """(exit code, stdout) with <procs> running and, with <log_age>, a transcript written that many seconds ago
        (without <folder>, no transcript folder); <files>: more names just written beside it; <find_exit>: a fake find
        that prints <find_prints> (a printf format) and exits so."""
        with tempfile.TemporaryDirectory() as d:
            logs = os.path.join(d, "rc", ".claude", "projects", "work")
            os.makedirs(logs if folder else os.path.join(d, "rc"))
            if log_age is not None:
                path = os.path.join(logs, "session.jsonl")
                with open(path, "w", encoding="utf-8"):
                    pass
                os.utime(path, (time.time() - log_age,) * 2)
            for name in files:
                with open(os.path.join(logs, name), "w", encoding="utf-8"):
                    pass
            with open(SCRIPT, encoding="utf-8") as f:
                script = f.read()
            self.assertEqual(script.count("home=/data/rc\n"), 1)
            script = script.replace("home=/data/rc\n", f"home={d}/rc\n")
            bindir = os.path.join(d, "bin")
            os.makedirs(bindir)
            listing = "".join(f"{p} {pp} {age} {name}\n" for p, pp, age, name in procs)
            ps = (f"[ \"$*\" = '-eo pid=,ppid=,etimes=,comm=' ] || exit 9\n"
                  f"cat <<'E'\n{listing}E\nexit {ps_exit}\n")
            fakes = [("systemctl", f"echo {pid}\nexit {ctl_exit}\n"), ("ps", ps)]
            if find_exit is not None:
                fakes.append(("find", f"printf '{find_prints}'\nexit {find_exit}\n"))
            for name, body in fakes:
                with open(os.path.join(bindir, name), "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(bindir, name), 0o755)
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, check=False,
                               env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"})
            self.assertEqual(r.stderr, "")
            return r.returncode, r.stdout

    def test_sessions_with_nothing_running_are_idle(self):
        """The session the server makes as it starts, and later ones left open, don't hold a refresh up for ever."""
        self.assertEqual(self.idle(SERVER), (0, ""))
        self.assertEqual(self.idle(SERVER + [(102, 100, 3 * DAY, "claude")], log_age=2 * 3600), (0, ""))

    def test_what_starts_with_a_session_isnt_a_command(self):
        """Its MCP servers, and their own children."""
        mcp = [(110, 101, 6 * DAY - 90, "python3"), (111, 110, 6 * DAY - 130, "node")]
        self.assertEqual(self.idle(SERVER + mcp), (0, ""))

    def test_a_running_command_is_busy_at_any_depth(self):
        shell = [(120, 101, 7200, "bash")]
        self.assertEqual(self.idle(SERVER + shell), (1, "busy: a session is running bash[120]\n"))
        code, out = self.idle(SERVER + [(110, 101, 6 * DAY - 9, "sh"), (121, 110, 7200, "make")])
        self.assertEqual((code, out), (1, "busy: a session is running make[121]\n"))

    def test_five_minutes_after_its_session(self):
        """What starts within 5 minutes of its session came with it; later, it's a command."""
        for after, busy in ((299, 0), (300, 0), (301, 1)):
            with self.subTest(after=after):
                self.assertEqual(self.idle(SERVER + [(110, 101, 6 * DAY - 4 - after, "sh")])[0], busy)

    def test_other_processes_dont_count(self):
        self.assertEqual(self.idle(SERVER + [(50, 1, 60, "cron"), (51, 50, 5, "sh")]), (0, ""))

    def test_a_recent_transcript_is_busy(self):
        code, out = self.idle(SERVER, log_age=600)
        self.assertEqual(code, 1)
        self.assertEqual(out, "busy: files written in the last 60 minutes: 1 (session.jsonl)\n")

    def test_the_servers_own_pointer_file_doesnt_count(self):
        """bridge-pointer.json alone is idle; a transcript beside it is still busy, and the only one counted."""
        pointer = ["bridge-pointer.json"]
        self.assertEqual(self.idle(SERVER, files=pointer), (0, ""))
        self.assertEqual(self.idle(SERVER, files=pointer, log_age=2 * 3600), (0, ""))
        self.assertEqual(self.idle(SERVER, files=pointer, log_age=600),
                         (1, "busy: files written in the last 60 minutes: 1 (session.jsonl)\n"))

    def test_many_recent_files_are_counted_and_two_named(self):
        """In the 200 characters pvebakery's log line keeps, however long the names are."""
        code, out = self.idle(SERVER, files=[f"{i:04}{'x' * 200}" for i in range(1500)])
        self.assertEqual(code, 1)
        self.assertRegex(out, r"\Abusy: files written in the last 60 minutes: 1500 "
                              r"\([0-9]{4}x{56}, [0-9]{4}x{56}\)\n\Z")
        self.assertLessEqual(len(out), 200)

    def test_odd_characters_in_a_name_dont_reach_the_log(self):
        """One line, plain characters, and a newline in a name doesn't make it two files."""
        self.assertEqual(self.idle(SERVER, files=["a\nb \x1b[31m$(id)*\u00e9"]),
                         (1, "busy: files written in the last 60 minutes: 1 (a?b???31m??id????)\n"))

    def test_no_server_is_idle(self):
        self.assertEqual(self.idle([], pid="0"), (0, ""))

    def test_a_process_list_that_cant_be_read_is_busy(self):
        self.assertEqual(self.idle(SERVER, ps_exit=1)[0], 1)

    def test_no_answer_from_systemd_is_busy(self):
        busy = (1, "busy: can't ask systemd for the server\n")
        self.assertEqual(self.idle(SERVER, pid="", ctl_exit=1), busy)
        self.assertEqual(self.idle(SERVER, pid=""), busy)

    def test_a_find_that_fails_part_way_is_busy(self):
        """Whatever it had printed by then."""
        busy = (1, "busy: can't read the transcripts\n")
        self.assertEqual(self.idle(SERVER, log_age=600, find_exit=1, find_prints="/a/b.jsonl\\0"), busy)

    def test_transcripts_that_cant_be_read_are_busy_and_none_yet_are_idle(self):
        self.assertEqual(self.idle(SERVER, find_exit=1), (1, "busy: can't read the transcripts\n"))
        self.assertEqual(self.idle(SERVER, folder=False), (0, ""))


if __name__ == "__main__":
    unittest.main()
