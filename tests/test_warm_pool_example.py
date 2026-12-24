"""examples/warm-pool's toy dispatcher (components/warm-pool/1.0.0/warm-pool.py) with a fake Proxmox API and fake
workers: what it writes for pvebakery, checked against pvebakery's own wait (pool.wait_released), and that no worker
takes a job without a reset that finished. Run: tests/run.sh tests/test_warm_pool_example.py"""
import http.client
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
COMPONENT = os.path.join(REPO, "examples", "warm-pool", "components", "warm-pool", "1.0.0")
sys.path.insert(0, os.path.join(REPO, "lib"))
from pvebakery import instance, pool

spec = importlib.util.spec_from_file_location("warm_pool", os.path.join(COMPONENT, "warm-pool.py"))
wp = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(wp)

TOKEN = "model-token-for-tests"
W1 = {"vmid": 9111, "address": "192.0.2.111", "hostKey": "ssh-ed25519 KEY1"}
W2 = {"vmid": 9112, "address": "192.0.2.112", "hostKey": "ssh-ed25519 KEY2"}


class Fakes:
    """The Proxmox side and the workers: each call is recorded, and waits while its gate is closed."""

    def __init__(self):
        self.events = []
        self.reset_gate, self.job_gate = threading.Event(), threading.Event()
        self.reset_gate.set()
        self.job_gate.set()
        self.broken = set()   # VMIDs whose rollback fails
        self.down = set()     # VMIDs that don't answer until they're rolled back
        self.stdin = []

    def rollback(self, vmid, end):
        self.reset_gate.wait(10)
        self.events.append(("rollback failed" if vmid in self.broken else "rollback", vmid))
        if vmid in self.broken:
            raise RuntimeError("rollback: no such snapshot")
        self.down.discard(vmid)

    def check(self, worker):
        if worker["vmid"] in self.down:
            raise subprocess.CalledProcessError(255, "ssh")

    def wait_ready(self, worker, end):
        pass

    def run_job(self, worker, stdin):
        self.events.append(("job", worker["vmid"]))
        self.stdin.append(stdin)
        self.job_gate.wait(10)
        return True, b"answer\n"


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.pool, self.state = os.path.join(d.name, "pool.json"), os.path.join(d.name, "state.json")
        self.jobs = os.path.join(d.name, "jobs")
        os.mkdir(self.jobs)
        self.queue = wp.Queue(self.jobs)
        self.fakes = Fakes()
        out = redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.d = self.dispatcher()
        self.addCleanup(self.finish_threads)   # runs before the redirect ends

    def finish_threads(self):
        self.fakes.reset_gate.set()
        self.fakes.job_gate.set()
        self.until(lambda: not self.d.busy)

    def dispatcher(self):
        return wp.Dispatcher(self.fakes, self.fakes, self.queue, TOKEN, self.pool, self.state)

    def write_pool(self, *workers):
        with open(self.pool + ".new", "w", encoding="utf-8") as f:
            json.dump({"workers": list(workers)}, f)
        os.replace(self.pool + ".new", self.pool)

    def held(self):
        with open(self.state, encoding="utf-8") as f:
            return json.load(f)["workers"]

    def until(self, what):
        end = time.monotonic() + 10
        while not what():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.005)

    def settle(self):
        """A pass, and the threads it started finished."""
        self.d.one_pass()
        self.until(lambda: not self.d.busy)

    def files(self):
        return sorted(os.listdir(self.jobs))


class Dispatch(Base):
    def test_a_job_runs_once_between_two_resets(self):
        self.write_pool(W1)
        self.queue.submit("one", b"say hello")
        self.settle()
        self.assertEqual(self.fakes.events, [("rollback", 9111)])   # new here: reset before its first job
        self.settle()
        self.assertEqual(self.fakes.events, [("rollback", 9111), ("job", 9111), ("rollback", 9111)])
        self.assertEqual(self.files(), ["one.result"])
        with open(self.queue.file("one", "result"), "rb") as f:
            self.assertEqual(f.read(), b"answer\n")
        self.assertEqual(self.fakes.stdin, [TOKEN.encode() + b"\nsay hello"])

    def test_one_job_per_worker_the_oldest_first(self):
        self.write_pool(W1, W2)
        for i, name in enumerate(("c", "b", "a")):
            self.queue.submit(name, b"x")
            os.utime(self.queue.file(name, "prompt"), (i, i))
        self.settle()
        self.fakes.job_gate.clear()
        self.d.one_pass()
        self.assertEqual(self.held(), {"9111": "job c", "9112": "job b"})
        self.d.one_pass()
        self.assertEqual(self.files(), ["a.prompt", "b.running", "c.running"])

    def test_no_pool_file_yet_is_no_workers(self):
        self.queue.submit("one", b"x")
        self.d.one_pass()
        self.assertEqual(self.held(), {})
        self.assertEqual(self.files(), ["one.prompt"])

    def test_a_pool_file_it_cant_read_leaves_the_state_alone(self):
        """pvebakery then sees no fresh state, so it waits: never a state that lets a worker go by mistake."""
        with open(self.pool, "w", encoding="utf-8") as f:
            f.write("{")
        with self.assertRaises(ValueError):
            self.d.one_pass()
        self.assertFalse(os.path.exists(self.state))

    def test_a_failed_reset_never_reuses_the_worker(self):
        self.fakes.broken.add(9111)
        self.write_pool(W1)
        self.queue.submit("one", b"x")
        self.settle()
        for _ in range(3):
            self.settle()
        self.assertEqual(self.fakes.events, [("rollback failed", 9111)])   # no job, and no retry yet
        self.assertEqual(self.held(), {"9111": "reset failed"})
        self.fakes.broken.clear()
        self.d.retry[9111] = 0   # a minute later
        self.settle()
        self.settle()
        self.assertEqual(self.fakes.events[1:], [("rollback", 9111), ("job", 9111), ("rollback", 9111)])

    def test_a_reset_that_fails_after_a_job(self):
        self.write_pool(W1)
        self.settle()
        self.fakes.broken.add(9111)
        self.queue.submit("one", b"x")
        self.queue.submit("two", b"x")
        self.settle()
        self.settle()
        self.assertEqual([e for e in self.fakes.events if e[0] == "job"], [("job", 9111)])
        self.assertEqual(self.files(), ["one.result", "two.prompt"])

    def test_no_ssh_after_the_rollback_is_a_failed_reset(self):
        self.write_pool(W1)
        self.queue.submit("one", b"x")
        with mock.patch.object(self.fakes, "wait_ready", side_effect=RuntimeError("no SSH")):
            self.settle()
        self.settle()
        self.assertNotIn(("job", 9111), self.fakes.events)

    def test_an_unexpected_error_doesnt_free_the_worker_for_a_job(self):
        self.write_pool(W1)
        self.queue.submit("one", b"x")
        with mock.patch.object(self.fakes, "rollback", side_effect=ZeroDivisionError), \
                mock.patch.object(threading, "excepthook"):
            self.settle()
        self.settle()
        self.assertEqual(self.held(), {"9111": "reset failed"})
        self.assertNotIn(("job", 9111), self.fakes.events)

    def test_a_job_that_fails_is_reset_too(self):
        self.write_pool(W1)
        self.settle()
        self.queue.submit("one", b"x")
        with mock.patch.object(self.fakes, "run_job", side_effect=OSError("no ssh")):
            self.settle()
        self.assertEqual(self.files(), ["one.failed"])
        self.assertEqual(self.fakes.events, [("rollback", 9111)] * 2)

    def test_a_result_that_cant_be_written_fails_the_job(self):
        """A full data volume: the job doesn't stay .running with nothing working on it, nor run again."""
        self.write_pool(W1)
        self.settle()
        self.queue.submit("one", b"the prompt")
        real = os.replace

        def full(src, dst):
            if src.endswith("one.result.tmp"):
                raise OSError(28, "No space left on device")
            real(src, dst)
        with mock.patch.object(os, "replace", side_effect=full):
            self.settle()
        self.assertEqual(self.files(), ["one.failed"], "no half-written file either")
        with open(self.queue.file("one", "failed"), "rb") as f:
            self.assertEqual(f.read(), b"the prompt")
        self.settle()
        self.assertEqual(self.fakes.events, [("rollback", 9111), ("job", 9111), ("rollback", 9111)], "run once")

    def test_a_worker_that_went_down_since_its_reset_doesnt_cost_the_job(self):
        self.write_pool(W1)
        self.settle()
        self.fakes.down.add(9111)   # its node restarted, and workers don't start at boot
        self.queue.submit("one", b"x")
        self.settle()
        self.assertEqual(self.files(), ["one.prompt"])
        self.settle()
        self.assertEqual(self.files(), ["one.result"])
        self.assertEqual(self.fakes.events, [("rollback", 9111)] * 2 + [("job", 9111), ("rollback", 9111)])

    def test_after_a_crash_the_job_is_queued_again_and_every_worker_reset_first(self):
        self.write_pool(W1)
        with open(self.queue.file("cut", "running"), "wb") as f:
            f.write(b"x")
        self.queue.requeue()
        self.assertEqual(self.files(), ["cut.prompt"])
        self.d = self.dispatcher()
        self.settle()
        self.settle()
        self.assertEqual(self.fakes.events, [("rollback", 9111), ("job", 9111), ("rollback", 9111)])
        self.assertEqual(self.files(), ["cut.result"])

    def test_a_worker_made_again_is_reset_before_use(self):
        self.write_pool(W1)
        self.settle()
        self.write_pool(dict(W1, hostKey="ssh-ed25519 NEWKEY"))
        self.queue.submit("one", b"x")
        self.settle()
        self.assertEqual(self.fakes.events, [("rollback", 9111)] * 2)


class State(Base):
    """What pvebakery reads, through its own wait."""

    def released(self, vmid, since):
        """Whether pool.wait_released lets <vmid> go now."""
        def read(script, timeout, what):
            self.assertIn(self.state, script)
            try:
                with open(self.state, encoding="utf-8") as f:
                    return 0, f"{os.stat(self.state).st_mtime:.9f}\n{f.read()}", ""
            except FileNotFoundError:
                return 1, "", ""
        d = mock.Mock(exec=read)
        d.name = "dispatcher"
        with mock.patch.object(pool, "POOL_RELEASE_TIMEOUT", -1):
            try:
                pool.wait_released(d, {"pool": {"state": self.state}}, vmid, since, None)
            except instance.BuildFailed:
                return False
        return True

    def test_rewritten_every_pass_while_a_job_runs(self):
        self.write_pool(W1)
        self.settle()
        self.queue.submit("one", b"x")
        self.fakes.job_gate.clear()
        self.d.one_pass()
        for _ in range(3):
            os.utime(self.state, (1, 1))
            self.d.one_pass()
            self.assertGreater(os.stat(self.state).st_mtime, 1)
            self.assertEqual(self.held(), {"9111": "job one"})

    def test_a_worker_taken_out_mid_job_is_held_until_its_reset_is_done(self):
        self.write_pool(W1, W2)
        self.settle()
        self.queue.submit("one", b"x")
        self.fakes.job_gate.clear()
        self.fakes.reset_gate.clear()
        self.d.one_pass()
        self.write_pool(W2)
        since = os.stat(self.pool).st_mtime
        self.assertFalse(self.released(9111, since))
        time.sleep(0.02)
        self.d.one_pass()
        self.assertEqual(self.held()["9111"], "job one")
        self.assertFalse(self.released(9111, since))
        self.fakes.job_gate.set()
        self.until(lambda: self.d.busy.get(9111) == "resetting")
        self.d.one_pass()
        self.assertFalse(self.released(9111, since))
        self.fakes.reset_gate.set()
        self.until(lambda: not self.d.busy)
        self.assertFalse(self.released(9111, since))   # until a pass says so
        self.d.one_pass()
        self.assertEqual(self.held(), {"9112": "ready"})
        self.assertTrue(self.released(9111, since))
        self.assertNotIn(9111, self.d.ready)

    def test_an_idle_or_failed_worker_taken_out_is_let_go_at_the_next_pass(self):
        self.fakes.broken.add(9112)
        self.write_pool(W1, W2)
        self.settle()
        self.d.one_pass()
        self.assertEqual(self.held(), {"9111": "ready", "9112": "reset failed"})
        self.write_pool()
        self.assertFalse(self.released(9112, os.stat(self.pool).st_mtime + 0.001))
        time.sleep(0.02)
        self.d.one_pass()
        for v in (9111, 9112):
            self.assertTrue(self.released(v, os.stat(self.pool).st_mtime))
        self.assertEqual((self.d.ready, self.d.retry), ({}, {}))

    def test_a_job_and_its_reset_fit_in_pvebakerys_wait(self):
        self.assertLessEqual(wp.JOB_LIMIT + wp.RESET_LIMIT + 600, pool.POOL_RELEASE_TIMEOUT)

    def test_idle(self):
        self.assertTrue(wp.idle(self.state))   # the service isn't running
        for what, idle in (("ready", True), ("reset failed", True), ("resetting", False), ("job one", False)):
            with open(self.state, "w", encoding="utf-8") as f:
                json.dump({"workers": {"9111": what, "9112": "ready"}}, f)
            self.assertEqual(wp.idle(self.state), idle, what)


class Submit(Base):
    def test_refuses_a_bad_name_a_long_prompt_and_a_name_in_use(self):
        for name in ("", "a/b", "../x", ".x", "a b", "a.b", "x" * 65):
            with self.assertRaises(ValueError, msg=name):
                self.queue.submit(name, b"x")
        with self.assertRaises(ValueError):
            self.queue.submit("long", b"x" * (wp.MAX_PROMPT + 1))
        self.queue.submit("one", b"x")
        for state in ("prompt", "running", "result", "failed"):
            self.assertEqual(self.files(), [f"one.{state}"])
            with self.assertRaises(ValueError, msg=state):
                self.queue.submit("one", b"y")
            following = {"prompt": "running", "running": "result", "result": "failed"}.get(state)
            if following:
                os.replace(self.queue.file("one", state), self.queue.file("one", following))

    def test_a_prompt_removed_by_hand_is_passed_over(self):
        self.queue.submit("kept", b"x")
        with mock.patch.object(self.queue, "names", return_value=["gone", "kept"]):
            self.assertEqual(self.queue.take(), "kept")

    def test_a_failed_submit_leaves_the_name_free(self):
        with mock.patch.object(os, "fchmod", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.queue.submit("one", b"x")
        self.assertEqual(self.files(), [])
        self.queue.submit("one", b"x")

    def test_a_submit_cut_off_says_which_file_to_remove(self):
        with open(self.queue.file("one", "new"), "wb"):
            pass
        with self.assertRaisesRegex(ValueError, r"cut off.*one\.new"):
            self.queue.submit("one", b"x")
        os.unlink(self.queue.file("one", "new"))
        self.queue.submit("one", b"x")

    def test_the_command(self):
        with mock.patch.object(wp, "Queue", lambda: self.queue), \
                mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(b"hello"))):
            self.assertEqual(wp.main(["submit", "one"]), 0)
        with open(self.queue.file("one", "prompt"), "rb") as f:
            self.assertEqual(f.read(), b"hello")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(wp.main([]), 2)


class SshCommand(Base):
    """Ssh.run_job, with a stand-in ssh that records its arguments and then runs $FAKE."""

    def setUp(self):
        super().setUp()
        ssh = os.path.join(self.dir, "ssh")
        with open(ssh, "w", encoding="utf-8") as f:
            f.write('#!/bin/bash\nprintf "%s\\n" "$@" > "$ARGS"\neval "$FAKE"\n')
        os.chmod(ssh, 0o755)
        self.args = os.path.join(self.dir, "args")
        for p in (mock.patch.object(wp, "RUN", self.dir),
                  mock.patch.dict(os.environ, {"PATH": f"{self.dir}:{os.environ['PATH']}", "ARGS": self.args})):
            p.start()
            self.addCleanup(p.stop)

    def run_job(self, fake, prompt=b"the prompt"):
        with mock.patch.dict(os.environ, {"FAKE": fake}):
            return wp.Ssh().run_job(W1, TOKEN.encode() + b"\n" + prompt)

    def test_the_token_is_on_stdin_only(self):
        self.assertEqual(self.run_job("cat"), (True, TOKEN.encode() + b"\nthe prompt"))
        with open(self.args, encoding="utf-8") as f:
            args = f.read()
        self.assertNotIn(TOKEN, args)
        self.assertNotIn("the prompt", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertTrue(args.endswith("job@192.0.2.111\n/usr/local/bin/warm-pool-job\n"), args)
        with open(os.path.join(self.dir, "known_hosts.9111"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "192.0.2.111 ssh-ed25519 KEY1\n")

    def test_a_failure_an_early_end_and_a_flood(self):
        self.assertEqual(self.run_job("cat >/dev/null; echo why; exit 3"), (False, b"exit 3\nwhy\n"))
        ok, out = self.run_job("exit 255", b"x" * wp.MAX_PROMPT)   # ends without reading its stdin
        self.assertEqual((ok, out), (False, b"exit 255\n"))
        with mock.patch.object(wp, "MAX_OUTPUT", 1000):
            ok, out = self.run_job("exec yes")
        self.assertFalse(ok)
        self.assertLess(len(out), 1100)

    def test_the_time_limit(self):
        with mock.patch.object(wp, "JOB_LIMIT", 3):
            ok, out = self.run_job("echo started; exec sleep 30")
        self.assertEqual((ok, out), (False, b"stopped after 3 s\nstarted\n"))

    def test_wait_ready(self):
        with mock.patch.dict(os.environ, {"FAKE": "exit 0"}):
            wp.Ssh().wait_ready(W1, time.monotonic())
        with mock.patch.dict(os.environ, {"FAKE": "echo refused >&2; exit 255"}), \
                self.assertRaisesRegex(RuntimeError, "no SSH after the rollback: refused"):
            wp.Ssh().wait_ready(W1, time.monotonic() - 1)


class JobScript(unittest.TestCase):
    def test_the_worker_side(self):
        """warm-pool-job.sh hands Claude Code the token in its environment and the prompt on stdin."""
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "claude"), "w", encoding="utf-8") as f:
                f.write('#!/bin/bash\necho "args: $*"\necho "token: $CLAUDE_CODE_OAUTH_TOKEN"\ncat\n')
            os.chmod(os.path.join(d, "claude"), 0o755)
            p = subprocess.run(["bash", os.path.join(COMPONENT, "warm-pool-job.sh")], capture_output=True, text=True,
                               input=f"{TOKEN}\nline 1\nline 2", check=False,
                               env={"HOME": d, "PATH": f"{d}:{os.environ['PATH']}"})
            self.assertEqual(p.stderr, "")
            self.assertEqual(p.stdout, "args: -p --permission-mode bypassPermissions --no-session-persistence\n"
                             f"token: {TOKEN}\nline 1\nline 2")


class Rollback(unittest.TestCase):
    """Proxmox.rollback against a scripted API."""

    def setUp(self):
        self.calls = []
        self.answers = {
            ("GET", "/cluster/resources?type=vm"): [[{"vmid": 9112, "node": "node1"}, {"vmid": 9111, "node": "node2"}]],
            ("POST", "/nodes/node2/qemu/9111/snapshot/clean/rollback"): ["UPID:node2:1:qmrollback:"],
            ("GET", "/nodes/node2/tasks/UPID%3Anode2%3A1%3Aqmrollback%3A/status"): [
                {"status": "running"}, http.client.BadStatusLine(""), OSError("no answer"),
                {"status": "stopped", "exitstatus": "OK"}],
            ("GET", "/nodes/node2/qemu/9111/status/current"): [{"status": "stopped"}],
            ("POST", "/nodes/node2/qemu/9111/status/start"): ["UPID:node2:2:qmstart:"],
            ("GET", "/nodes/node2/tasks/UPID%3Anode2%3A2%3Aqmstart%3A/status"): [
                {"status": "stopped", "exitstatus": "WARNINGS: 1"}],
        }
        with mock.patch.object(wp.ssl, "create_default_context") as tls:
            tls.return_value.verify_flags = wp.ssl.VERIFY_X509_STRICT
            self.p = wp.Proxmox("https://192.0.2.10:8006/", "warm-pool@pve!dispatcher", "secret")
        self.p.call = self.call
        p = mock.patch.object(wp.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def call(self, method, path):
        self.calls.append((method, path.rpartition("/")[2]))
        answer = self.answers[method, path].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def test_rolled_back_waited_for_and_started(self):
        self.p.rollback(9111, time.monotonic() + 60)
        self.assertEqual([c for c in self.calls if c[0] == "POST"], [("POST", "rollback"), ("POST", "start")])
        self.assertFalse([a for a in self.answers.values() if a], "an answer not asked for")

    def test_a_task_that_fails_or_never_ends(self):
        status = ("GET", "/nodes/node2/tasks/UPID%3Anode2%3A1%3Aqmrollback%3A/status")
        self.answers[status] = [{"status": "stopped", "exitstatus": "VM is locked"}]
        with self.assertRaisesRegex(RuntimeError, "VM is locked"):
            self.p.rollback(9111, time.monotonic() + 60)
        self.assertNotIn(("POST", "start"), self.calls)
        self.answers["POST", "/nodes/node2/qemu/9111/snapshot/clean/rollback"] = ["UPID:node2:1:qmrollback:"]
        self.answers["GET", "/cluster/resources?type=vm"] = [[{"vmid": 9111, "node": "node2"}]]
        self.answers[status] = [{"status": "running"}]
        with self.assertRaisesRegex(RuntimeError, "not finished in time"):
            self.p.rollback(9111, time.monotonic() - 1)

    def test_a_vm_the_token_cant_see(self):
        with self.assertRaisesRegex(RuntimeError, "9999 isn't visible"):
            self.p.rollback(9999, time.monotonic() + 60)

    def test_https_only(self):
        with self.assertRaises(ValueError):
            wp.Proxmox("http://192.0.2.10:8006", "a@pve!b", "secret")


if __name__ == "__main__":
    unittest.main()
