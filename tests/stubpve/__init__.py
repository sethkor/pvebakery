"""stubpve: a stand-in Proxmox VE node and cluster for the tests, so nothing here ever needs a real one.

The stubs are executables, not mocks inside the code under test: the code runs `qm`, `pct`, `pvesh`, `ssh` and the
rest as it would on a node, and each call lands in a stub that keeps the cluster's state in a JSON file and logs the
call. A test sets the state (nodes, guests, injected failures), runs the code, and reads the state and the call log.

Two kinds, each its own script answering by the name it was called as:

- ``node`` (node.py): one node's qm, pct, pvesh (the API paths the builder uses: guests, containers, the guest agent,
  HA, replication, storage content), pvesm, qemu-img, zstd, systemctl, systemd-run, lxc-usernsexec, the journal export
  hook, and ssh to the other nodes (each node's files under ``<dir>/nodes/<node>/``). State: ``<dir>/node.json``.
- ``cluster`` (cluster.py): the cluster-wide pvesh, pvesm and systemctl the setup commands use (storage and parent
  downloads), plus a zfs (zfs.sh) and an ssh that runs the remote command here (ssh-local.sh). State:
  ``<dir>/state.json``.

Three ways to run them, all with the same argv, stdin, state, output and exit codes:

- as processes: put ``stub.dir`` first on PATH (``stub.env()``), or name each tool through the environment
  (``stub.tool_env()``: ``PVEBAKERY_QM=<dir>/qm`` and so on);
- in this process (``stub.in_process(test, module)``): ``module.subprocess.run`` runs the Python stubs with exec()
  instead of starting an interpreter per call, which is most of a large suite's time. ssh's hand-over to qm or pct
  on "that node" chains in-process too; anything only a process can do raises NeedsSubprocess;
- served (``stub.serve(test)``): for code that runs a shell script which then calls the tools, bash clients first on
  PATH send each call to a thread in this process, which runs the stub as in_process does.

This node's name is ``node`` (``$STUBPVE_NODE``), never the host's, so results don't depend on where the tests run.
The stubs need Python 3 and bash; the code they stand in front of may need more (see tests/run.sh: Linux).
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))

# The names each kind installs, and the file each is a copy of. The journal export hook's name is the node state's
# audit_tool (node.py), "pvebakery-vm-audit" unless a test changes both.
NODE_TOOLS = ("qm", "pct", "pvesh", "pvesm", "qemu-img", "zstd", "ssh", "systemctl", "systemd-run",
              "lxc-usernsexec", "pvebakery-vm-audit")
CLUSTER_TOOLS = ("pvesh", "pvesm", "systemctl")
CLUSTER_EXTRAS = {"zfs": "zfs.sh", "local-ssh": "ssh-local.sh", "no-ssh": "no-ssh.sh"}
KINDS = {"node": ("node.py", "node.json", NODE_TOOLS), "cluster": ("cluster.py", "state.json", CLUSTER_TOOLS)}


class Stub:
    """A stub cluster in its own directory (``dir``): the tools, the state file, the call log.

    ``kind``: "node" or "cluster". ``state``: the initial state (a dict, written as JSON). ``node``: this node's name.
    ``tools``: the names to install (default: every one of the kind). ``directory``: use this directory (it must
    exist) instead of a new temporary one, which close() then leaves in place. Use ``Stub.for_test(test, ...)`` to
    have the directory removed when the test ends.
    """

    def __init__(self, kind="node", state=None, node="node1", tools=None, directory=None):
        if kind not in KINDS:
            raise ValueError(f"kind: one of {', '.join(KINDS)}, not {kind!r}")
        script, state_name, default_tools = KINDS[kind]
        self.kind, self.node = kind, node
        self._own = directory is None
        self.dir = tempfile.mkdtemp(prefix="stubpve-") if directory is None else os.path.abspath(directory)
        self.state_file = os.path.join(self.dir, state_name)
        with open(os.path.join(HERE, script), encoding="utf-8") as f:
            text = f.read()
        self.tools = tuple(tools if tools is not None else default_tools)
        for name in self.tools:
            self._install(name, text)
        if kind == "cluster":
            for name, src in CLUSTER_EXTRAS.items():
                with open(os.path.join(HERE, src), encoding="utf-8") as f:
                    self._install(name, f.read())
        self.write(state if state is not None else ({"nodes": {node: "online"}, "files": {}} if kind == "cluster"
                                                     else {}))

    @classmethod
    def for_test(cls, test, **kw):
        """A Stub whose directory is removed when <test> ends."""
        stub = cls(**kw)
        test.addCleanup(stub.close)
        return stub

    def close(self):
        if self._own:
            shutil.rmtree(self.dir, ignore_errors=True)

    def _install(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, 0o755)

    def path(self, tool):
        """The installed tool's path (KeyError for one that isn't installed)."""
        if tool not in self.tools and not (self.kind == "cluster" and tool in CLUSTER_EXTRAS):
            raise KeyError(f"{tool}: not installed in this {self.kind} stub")
        return os.path.join(self.dir, tool)

    # ---- state and calls ----------------------------------------------------------------------------------------

    def read(self):
        with open(self.state_file, encoding="utf-8") as f:
            return json.load(f)

    def write(self, state):
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(state, f)
        return state

    def update(self, **kw):
        """Merge <kw> into the state at its top level; returns the new state."""
        st = self.read()
        st.update(kw)
        return self.write(st)

    def calls(self):
        """The call log as text, one call a line ("qm start 9001"); "" before the first call."""
        try:
            with open(os.path.join(self.dir, "calls"), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def clear_calls(self):
        open(os.path.join(self.dir, "calls"), "w").close()

    # ---- wiring the code under test to the stubs -----------------------------------------------------------------

    def stub_env(self):
        """The variables the stubs themselves read."""
        return {"STUBPVE": self.dir, "STUBPVE_NODE": self.node}

    def env(self, base=None):
        """<base> (default os.environ) with the stubs' variables, and the stubs first on PATH."""
        env = dict(os.environ if base is None else base)
        env.update(self.stub_env())
        env["PATH"] = self.dir + os.pathsep + env.get("PATH", os.defpath)
        return env

    def tool_env(self, prefix="PVEBAKERY_"):
        """{<prefix><TOOL>: path} for code that names its tools through the environment: PVEBAKERY_QM,
        PVEBAKERY_QEMU_IMG, PVEBAKERY_LXC_USERNSEXEC, PVEBAKERY_SYSTEMD_RUN, ... (the journal export hook as
        <prefix>VM_AUDIT)."""
        names = self.tools + (tuple(CLUSTER_EXTRAS) if self.kind == "cluster" else ())
        out = {}
        for t in names:
            key = "VM_AUDIT" if t == "pvebakery-vm-audit" else t.upper().replace("-", "_")
            out[prefix + key] = os.path.join(self.dir, t)
        return out

    def activate(self, test, path=True):
        """For the rest of <test>: the stubs' variables in os.environ (and the stubs first on PATH)."""
        p = mock.patch.dict(os.environ, self.env() if path else self.stub_env())
        p.start()
        test.addCleanup(p.stop)

    def in_process(self, test, module):
        """For the rest of <test>: <module>'s subprocess.run runs this stub's Python tools in this process (anything
        else as before), and the stubs' variables are in os.environ, where those runs read them."""
        self.activate(test, path=False)
        stub_dir = self.dir

        def run(argv, input=None, stdin=None, capture_output=False, text=False, check=False, timeout=None, **kw):
            path = _python_stub(argv[0], stub_dir)
            if path is None or kw:
                return subprocess.run(argv, input=input, stdin=stdin, capture_output=capture_output, text=text,
                                      check=check, timeout=timeout, **kw)
            data = stdin.read() if stdin is not None else input if input is not None else b""
            try:
                rc, out, err = run_stub(path, argv, data.encode() if isinstance(data, str) else data, timeout,
                                        stub_dir)
            except _Signalled:
                signal.raise_signal(signal.SIGTERM)   # the handler runs (and raises) here, as in subprocess.run's wait
                raise NeedsSubprocess(f"{shlex.join(argv)}: SIGTERM's handler returned; the stub would go on") from None
            except _TimedOut:
                raise subprocess.TimeoutExpired(argv, timeout) from None
            if not capture_output:   # a process would have written to this one's stdout and stderr
                os.write(1, out)
                os.write(2, err)
                out = err = None
            elif text:
                out, err = out.decode(), err.decode()
            if check and rc:
                raise subprocess.CalledProcessError(rc, argv, out, err)
            return subprocess.CompletedProcess(argv, rc, out, err)

        sp = types.ModuleType("subprocess")
        sp.__dict__.update(vars(subprocess))
        sp.run = run
        p = mock.patch.object(module, "subprocess", sp)
        p.start()
        test.addCleanup(p.stop)

    def serve(self, test, names=None):
        """For the rest of <test>: bash clients named <names> (default: the kind's Python tools) in <dir>/clients
        (returned: put it first on PATH), each call served by a thread in this process until the test ends. The
        test's own thread is in subprocess.run meanwhile, reading the script's pipes."""
        names = tuple(names or self.tools)
        clients = os.path.join(self.dir, "clients")
        os.makedirs(clients, exist_ok=True)
        with open(os.path.join(HERE, "client.sh"), encoding="utf-8") as f:
            text = f.read()
        for name in names:
            with open(os.path.join(clients, name), "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(os.path.join(clients, name), 0o755)
        server = socketserver.TCPServer(("127.0.0.1", 0), _Call)
        server.stub_dir, server.names = self.dir, names
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join()
            server.server_close()
        test.addCleanup(stop)
        with open(os.path.join(self.dir, "server-port"), "w") as f:
            f.write(str(server.server_address[1]))
        return clients


# ---- running a stub in this process ------------------------------------------------------------------------------

class NeedsSubprocess(BaseException):
    """A stub run in-process tried something only a process can do (the test fails with it)."""


class _Exec(BaseException):
    def __init__(self, path, argv):
        super().__init__(path)
        self.path, self.argv = path, argv


class _Signalled(BaseException):
    """The stub SIGTERMed its parent, whose handler is a function: the stub ends there."""


class _TimedOut(BaseException):
    """The stub slept to the caller's timeout."""


def _python_stub(argv0, stub_dir):
    """The path of the Python stub in <stub_dir> that <argv0> names (as a path, or on PATH), or None: run it for real.
    lxc-usernsexec stays a process: it runs real commands that write to its own stdout."""
    path = argv0 if os.sep in argv0 else shutil.which(argv0)
    if not path or os.path.dirname(os.path.abspath(path)) != stub_dir or os.path.basename(path) == "lxc-usernsexec":
        return None
    with open(path, encoding="utf-8") as f:
        return path if f.readline().startswith("#!/usr/bin/env python3") else None


_COMPILED = {}


def run_stub(path, argv, data=b"", timeout=None, stub_dir=None):
    """Run the Python stub <path> as <argv> with stdin <data> in this process → (returncode, stdout, stderr) as bytes,
    all as a process would. os.execv to another stub in <stub_dir> (ssh handing over to qm on "that node") runs that
    one next, with the same stdin; to anything else, a real process. A stub that SIGTERMs its parent raises
    _Signalled if this process's handler is a function, and does nothing if SIGTERM is ignored; a sleep is skipped,
    or raises _TimedOut once it reaches <timeout>. Anything else only a process can do raises NeedsSubprocess."""
    stub_dir = stub_dir or os.path.dirname(os.path.abspath(path))

    def refuse(*a):
        raise NeedsSubprocess(f"{shlex.join(argv)}: {a}")

    def kill(pid, sig):
        handler = signal.getsignal(signal.SIGTERM)
        if pid != os.getppid() or sig != signal.SIGTERM or handler == signal.SIG_DFL:
            refuse(pid, sig)   # SIG_DFL would end this process: the test runner
        if handler != signal.SIG_IGN:
            raise _Signalled()

    def sleep(seconds):
        if timeout is not None and seconds >= timeout:
            raise _TimedOut()

    def execv(p, av):
        raise _Exec(p, av)

    out = io.TextIOWrapper(io.BytesIO(), write_through=True)
    err = io.TextIOWrapper(io.BytesIO(), write_through=True)
    saved = sys.argv, sys.stdin, sys.stdout, sys.stderr
    sys.argv, sys.stdin, sys.stdout, sys.stderr = list(argv), io.TextIOWrapper(io.BytesIO(data)), out, err
    rc = 0
    try:
        with mock.patch.object(os, "execv", execv), mock.patch.object(os, "kill", kill), \
                mock.patch.object(time, "sleep", sleep):
            while True:
                with open(path, encoding="utf-8") as f:
                    src = f.read()
                code = _COMPILED.get(src) or _COMPILED.setdefault(src, compile(src, path, "exec"))
                try:   # the stub, as its own process would run it
                    exec(code, {"__name__": "__main__", "__file__": path})   # noqa: S102
                    break
                except _Exec as e:   # ssh → qm/pct on "that node": the next stub, same stdin
                    path, sys.argv = _python_stub(e.path, stub_dir), list(e.argv)
                    if path is None:
                        p = subprocess.run([e.path, *e.argv[1:]], input=sys.stdin.buffer.read(), capture_output=True,
                                           check=False)
                        out.buffer.write(p.stdout)
                        err.buffer.write(p.stderr)
                        rc = p.returncode
                        break
    except SystemExit as e:
        if e.code is None or isinstance(e.code, int):
            rc = e.code or 0
        else:
            print(e.code, file=err)
            rc = 1
    except Exception:   # noqa: BLE001 (an uncaught error in the stub: its traceback, exit status 1)
        traceback.print_exc(file=err)
        rc = 1
    finally:
        sys.argv, sys.stdin, sys.stdout, sys.stderr = saved
    return rc, out.buffer.getvalue(), err.buffer.getvalue()


class _Call(socketserver.StreamRequestHandler):
    def handle(self):
        buf = b""
        while buf.count(b"\0") < 2 or buf.count(b"\0") < int(buf.split(b"\0", 1)[0]) + 2:
            chunk = self.request.recv(65536)
            if not chunk:
                return   # the client died mid-call: nothing to answer
            buf += chunk
        _, name, *args = buf.split(b"\0")[:int(buf.split(b"\0", 1)[0]) + 2]
        if os.fsdecode(name) not in self.server.names:   # only the stubs it was started for, never a path
            return
        path = os.path.join(self.server.stub_dir, os.fsdecode(name))
        with contextlib.suppress(BrokenPipeError):
            rc, out, err = run_stub(path, [path, *map(os.fsdecode, args)], b"", None, self.server.stub_dir)
            self.wfile.write(b"%d\0%s\0%s\0" % (rc, out, err))
