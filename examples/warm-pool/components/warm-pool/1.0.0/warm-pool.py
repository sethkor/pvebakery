#!/usr/bin/python3
"""A toy dispatcher for a pvebakery warm pool: one job, one worker, then the worker is rolled back.

  warm-pool run            the service (warm-pool.service), as the user warmpool
  warm-pool submit NAME    queue a job: the prompt on stdin
  warm-pool idle           exit 0 when no job or reset is running (the launch template's idleCheck)

A job is a file in JOBS: NAME.prompt (waiting), NAME.running, then NAME.result (what Claude answered) or NAME.failed
(why, and any output; the prompt if that couldn't be written). Several jobs run at once, one per worker.

The contract with pvebakery (docs/tree.md, "warm-pool"): it writes POOL, the workers this dispatcher may use. Every
pass here reads POOL and only then rewrites STATE, which lists every worker still in POOL or still busy. pvebakery
replaces a worker once it's out of POOL and a STATE written since then doesn't list it.

One rule keeps jobs apart: a worker takes a job only after a reset that this process saw finish. So a new worker, a
worker whose job was cut off by a crash or a reboot, and one whose last reset failed are all rolled back first.

Standard library only. Job output is untrusted: it's stored, up to MAX_OUTPUT, and never interpreted."""
import contextlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

ETC = "/etc/pvebakery"
CONFIG = f"{ETC}/warm-pool.json"        # {"api": "https://<node>:8006", "tokenId": "<user>@<realm>!<name>"}
CA = f"{ETC}/pve-root-ca.pem"           # what the API's certificate must chain to
KEY = f"{ETC}/pool-key"                 # made by warm-pool-launch; its .pub is what each worker accepts
POOL = f"{ETC}/pool.json"               # written by pvebakery
RUN = "/run/warm-pool"                  # gone when the service stops, so a stopped dispatcher has no STATE
STATE = f"{RUN}/state.json"             # read by pvebakery
JOBS = "/data/jobs"                     # on the data volume: queued jobs and results outlive a slot swap

PASS_SECONDS = 2
# Together well under the hour pvebakery waits for a worker to be let go (pool.POOL_RELEASE_TIMEOUT)
JOB_LIMIT = 30 * 60
RESET_LIMIT = 15 * 60
RETRY_AFTER = 60                        # after a failed reset
MAX_PROMPT = 256 << 10
MAX_OUTPUT = 4 << 20
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
API_ERRORS = (OSError, http.client.HTTPException, ValueError)   # no answer, a refusal (HTTPError), not JSON
FAILURES = (*API_ERRORS, KeyError, RuntimeError, subprocess.SubprocessError)


def log(text):
    print(text, flush=True)


def write_atomic(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)   # half a file on a full disk only takes up room
        raise


class Proxmox:
    """The few API calls a reset needs. The token's user has a role on the workers' VMs and nothing else."""

    def __init__(self, api, token_id, secret, ca=CA):
        self.api = api.rstrip("/")
        if not self.api.startswith("https://"):
            raise ValueError(f"{CONFIG}: api must be an https:// URL")
        self.auth = f"PVEAPIToken={token_id}={secret}"
        self.tls = ssl.create_default_context(cafile=ca)   # the chain and the name are both checked
        # Python 3.13 also refuses a CA certificate without the keyUsage extension, which a Proxmox VE cluster made
        # some time ago has. Only that strictness goes: the chain and the name are still checked.
        self.tls.verify_flags &= ~ssl.VERIFY_X509_STRICT

    def call(self, method, path):
        req = urllib.request.Request(f"{self.api}/api2/json{path}", method=method, headers={"Authorization": self.auth},
                                     data=b"" if method == "POST" else None)
        with urllib.request.urlopen(req, timeout=30, context=self.tls) as r:
            return json.load(r)["data"]

    def node_of(self, vmid):
        """Where the worker is now: asked each time, as pvebakery may have made it again on another node."""
        for vm in self.call("GET", "/cluster/resources?type=vm"):
            if vm.get("vmid") == vmid:
                return vm["node"]
        raise RuntimeError(f"VM {vmid} isn't visible to the API token: missing, or its ACL entry is")

    def run_task(self, node, path, end):
        """Start a task and wait for it to finish. An error while asking is tried again until <end>: the task goes on
        whether or not the API answers, and the worker is best held until it's over."""
        upid = self.call("POST", path)
        while True:
            try:
                task = self.call("GET", f"/nodes/{node}/tasks/{urllib.parse.quote(upid, safe='')}/status")
            except API_ERRORS as e:
                task = {"status": f"not known ({e})"}
            if task["status"] == "stopped":
                how = task.get("exitstatus", "")
                if how == "OK" or how.startswith("WARNINGS"):
                    return
                raise RuntimeError(f"{path}: {how}")
            if time.monotonic() > end:
                raise RuntimeError(f"{path}: not finished in time, last status {task['status']}")
            time.sleep(2)

    def rollback(self, vmid, end):
        """Back to the snapshot `clean`, running. The snapshot has no memory state, so Proxmox stops the VM, puts the
        disk back and leaves it stopped: nothing of the last job, on disk or in memory, is left when it starts."""
        node = self.node_of(vmid)
        vm = f"/nodes/{node}/qemu/{vmid}"
        self.run_task(node, f"{vm}/snapshot/clean/rollback", end)
        if self.call("GET", f"{vm}/status/current")["status"] != "running":
            self.run_task(node, f"{vm}/status/start", end)


class Ssh:
    """Commands on a worker, as its unprivileged user `job`, accepting only the host key pvebakery read from it."""

    def argv(self, worker, command):
        known = f"{RUN}/known_hosts.{worker['vmid']}"
        write_atomic(known, f"{worker['address']} {worker['hostKey']}\n".encode())
        options = ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={known}",
                   "GlobalKnownHostsFile=/dev/null", "ConnectTimeout=10", "ServerAliveInterval=15",
                   "ServerAliveCountMax=4", "ForwardAgent=no", "ForwardX11=no", "LogLevel=ERROR")
        return ["ssh", "-F", "none", "-T", "-i", KEY, *(x for o in options for x in ("-o", o)),
                f"job@{worker['address']}", command]

    def check(self, worker):
        """Raises SubprocessError unless the worker answers."""
        subprocess.run(self.argv(worker, "true"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=60, check=True)

    def wait_ready(self, worker, end):
        while True:
            try:
                self.check(worker)
                return
            except subprocess.SubprocessError as e:
                if time.monotonic() > end:
                    why = (e.stderr or b"").decode(errors="replace").strip()
                    raise RuntimeError(f"no SSH after the rollback: {why or e}") from e
            time.sleep(3)

    def run_job(self, worker, stdin):
        """(ok, output) of one job. The model token is in <stdin>, never in an argument or a file."""
        with subprocess.Popen(self.argv(worker, "/usr/local/bin/warm-pool-job"), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as p:
            late = threading.Event()
            timer = threading.Timer(JOB_LIMIT, lambda: (late.set(), p.kill()))
            timer.start()
            try:
                try:
                    p.stdin.write(stdin)
                    p.stdin.close()
                except BrokenPipeError:
                    pass   # it ended early: its exit code and output say why
                out = p.stdout.read(MAX_OUTPUT + 1)
                if len(out) > MAX_OUTPUT:
                    return False, b"stopped: too much output\n" + out[:MAX_OUTPUT]
                code = p.wait()
            finally:
                timer.cancel()
                p.kill()   # does nothing once it has ended
        if late.is_set():
            return False, f"stopped after {JOB_LIMIT} s\n".encode() + out
        return code == 0, out if code == 0 else f"exit {code}\n".encode() + out


class Queue:
    """The jobs directory."""

    def __init__(self, path=JOBS):
        self.path = path

    def file(self, name, state):
        return os.path.join(self.path, f"{name}.{state}")

    def names(self, state):
        """Oldest first."""
        found = []
        for e in os.scandir(self.path):
            name, _, ending = e.name.rpartition(".")
            if ending == state and JOB_NAME.fullmatch(name) and e.is_file(follow_symlinks=False):
                with contextlib.suppress(FileNotFoundError):   # removed by hand just now
                    found.append((e.stat().st_mtime, name))
        return [name for _, name in sorted(found)]

    def submit(self, name, prompt):
        if not JOB_NAME.fullmatch(name):
            raise ValueError("a job's name is letters, digits, _ and -, at most 64")
        if len(prompt) > MAX_PROMPT:
            raise ValueError(f"the prompt is over {MAX_PROMPT} bytes")
        if any(os.path.lexists(self.file(name, s)) for s in ("prompt", "running", "result", "failed")):
            raise ValueError(f"there's a job {name} already: use another name, or remove its files")
        tmp = self.file(name, "new")   # renamed once whole, so the dispatcher never reads half a prompt
        try:
            with open(tmp, "xb") as f:
                try:
                    os.fchmod(f.fileno(), 0o644)   # submitted by root, read by the service (the directory is 0750)
                    f.write(prompt)
                    f.flush()
                except OSError:
                    os.unlink(tmp)   # a full disk, say: the name stays free
                    raise
        except FileExistsError:
            raise ValueError(f"another submit of job {name} is running, or one was cut off: if none runs, remove "
                             f"{tmp}") from None
        os.replace(tmp, self.file(name, "prompt"))

    def requeue(self):
        """At start: a job that was running when the last dispatcher stopped is run again, from the beginning."""
        for name in self.names("running"):
            log(f"job {name}: cut off, queued again")
            self.put_back(name)

    def put_back(self, name):
        os.replace(self.file(name, "running"), self.file(name, "prompt"))

    def take(self):
        """The oldest waiting job's name, now running, or None."""
        for name in self.names("prompt"):
            with contextlib.suppress(FileNotFoundError):   # removed by hand just now
                os.replace(self.file(name, "prompt"), self.file(name, "running"))
                return name
        return None

    def prompt(self, name):
        with open(self.file(name, "running"), "rb") as f:
            return f.read(MAX_PROMPT)

    def finish(self, name, ok, output):
        """Raises OSError if the output can't be written (a full volume, say). The job has failed then, its .failed the
        prompt: a rename needs no space, and queued again it would run, and fail to be written, over and over. Only if
        that rename fails too (a read-only volume, say) does it stay .running, until the next start queues it again."""
        try:
            write_atomic(self.file(name, "result" if ok else "failed"), output)
        except OSError:
            os.replace(self.file(name, "running"), self.file(name, "failed"))
            raise
        with contextlib.suppress(FileNotFoundError):   # removed by hand just now
            os.unlink(self.file(name, "running"))


class Dispatcher:
    def __init__(self, proxmox, ssh, queue, model_token, pool=POOL, state=STATE):
        self.proxmox, self.ssh, self.queue, self.model_token = proxmox, ssh, queue, model_token
        self.pool_path, self.state_path = pool, state
        self.lock = threading.Lock()
        self.busy = {}    # vmid → "job NAME" or "resetting": its thread hasn't finished with it
        self.ready = {}   # vmid → its POOL row, for a worker that has been reset and not used since
        self.retry = {}   # vmid → when to try its reset again

    def read_pool(self):
        """{vmid: row}. No file yet: no workers."""
        try:
            with open(self.pool_path, encoding="utf-8") as f:
                return {w["vmid"]: w for w in json.load(f)["workers"]}
        except FileNotFoundError:
            return {}

    def one_pass(self):
        """Read POOL, start what can start, then rewrite STATE. Never waits for a job: each has its own thread."""
        pool = self.read_pool()
        with self.lock:
            # Out of the pool, or made again since its reset (another host key): not ready any more
            self.ready = {v: row for v, row in self.ready.items() if pool.get(v) == row}
            self.retry = {v: t for v, t in self.retry.items() if v in pool}
            for vmid, worker in pool.items():
                if vmid in self.busy:
                    continue
                if vmid in self.ready:
                    job = self.queue.take()
                    if job:
                        del self.ready[vmid]
                        self.start(worker, job)
                elif time.monotonic() >= self.retry.get(vmid, 0):
                    self.start(worker, None)
            held = {str(v): self.busy.get(v) or ("ready" if v in self.ready else "reset failed")
                    for v in sorted({*pool, *self.busy})}
        write_atomic(self.state_path, json.dumps({"workers": held}, indent=1).encode() + b"\n")

    def start(self, worker, job):
        self.busy[worker["vmid"]] = f"job {job}" if job else "resetting"
        threading.Thread(target=self.use, args=(worker, job), daemon=True).start()

    def use(self, worker, job):
        """A worker's thread: its job, if any, then its reset. It's busy, so held, until both are over."""
        vmid = worker["vmid"]
        reset = False
        try:
            if job:
                self.do_job(worker, job)
                with self.lock:
                    self.busy[vmid] = "resetting"
            end = time.monotonic() + RESET_LIMIT
            self.proxmox.rollback(vmid, end)
            self.ssh.wait_ready(worker, end)
            reset = True
            log(f"worker {vmid}: reset")
        except FAILURES as e:
            log(f"worker {vmid}: reset failed, next try in {RETRY_AFTER} s: {type(e).__name__}: {e}")
        finally:   # whatever went wrong, the worker isn't used again before a reset that works
            with self.lock:
                if reset:
                    self.ready[vmid] = worker
                else:
                    self.retry[vmid] = time.monotonic() + RETRY_AFTER
                del self.busy[vmid]

    def do_job(self, worker, job):
        """Its failure, of any kind, is the job's result: the worker's reset follows all the same. A worker that has
        gone down since its reset (its node restarted, say: workers don't start at boot) doesn't get the job, which
        waits for another; the reset starts it again. Only before the job: one that kills its worker isn't run again."""
        try:
            self.ssh.check(worker)
        except FAILURES as e:
            log(f"job {job}: worker {worker['vmid']} doesn't answer, queued again: {type(e).__name__}")
            self.queue.put_back(job)
            return
        log(f"job {job}: on worker {worker['vmid']}")
        try:
            ok, output = self.ssh.run_job(worker, self.model_token.encode() + b"\n" + self.queue.prompt(job))
        except FAILURES as e:
            ok, output = False, f"{type(e).__name__}: {e}\n".encode()
        try:
            self.queue.finish(job, ok, output)
            log(f"job {job}: {'done' if ok else 'failed'}")
        except OSError as e:
            log(f"job {job}: its output is lost, it couldn't be written: {e}")


def credential(name):
    """A secret systemd hands the service (LoadCredential=): pvebakery's file is root's, and the service isn't root."""
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], name), encoding="utf-8") as f:
        value = f.read().strip()
    if not value or len(value.split()) != 1:
        raise ValueError(f"secret {name}: expected one word")
    return value


def run():
    with open(CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    queue = Queue()
    queue.requeue()
    dispatcher = Dispatcher(Proxmox(config["api"], config["tokenId"], credential("pve-token")), Ssh(), queue,
                            credential("claude-token"))
    while True:
        dispatcher.one_pass()   # an error ends the service, and systemd starts it again: every worker is then reset
        time.sleep(PASS_SECONDS)


def idle(state=STATE):
    """Whether a refresh would cut anything off. Waiting jobs don't count: they move with the data volume."""
    try:
        with open(state, encoding="utf-8") as f:
            workers = json.load(f)["workers"]
    except FileNotFoundError:
        return True   # the service isn't running
    busy = [f"{v} ({what})" for v, what in workers.items() if what == "resetting" or what.startswith("job ")]
    if busy:
        print(f"busy: {', '.join(busy)}")
    return not busy


def main(args):
    if args == ["run"]:
        run()
    if args == ["idle"]:
        return 0 if idle() else 1
    if len(args) == 2 and args[0] == "submit":
        try:
            Queue().submit(args[1], sys.stdin.buffer.read(MAX_PROMPT + 1))
        except (OSError, ValueError) as e:
            print(f"warm-pool: {e}", file=sys.stderr)
            return 1
        return 0
    print("usage: warm-pool run | submit NAME | idle", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
