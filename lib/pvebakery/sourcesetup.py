"""Setting up a secret source on the cluster: `pvebakery secret-source set-credential` writes a source's credential
once, for every node, and `pvebakery secret-source check` reports, for each node that can be the runner, whether
each source's provider CLI is there (and at what version), whether its credential is readable, and whether a test
ref reads, as `secret-source test` reads it. Neither ever prints, logs or passes on a command line a credential or a
value: set-credential reads it from a prompt that doesn't echo, or from stdin, and check opens a credential file only
to see that it's a non-empty file root can read.

Which source is which provider comes from its command's name, the reference wrappers' (docs/secret-sources.md):
pvebakery-op (1Password: op, and the token file) and pvebakery-aws (the AWS CLI, and the AWS config file with the
certificate, key and signing helper its credential_process names). Any other command source is checked for the
command itself and the absolute paths in its env, a file source for its file."""
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

from pvebakery import config, pve, secretsrc

SOURCES_DIR = config.env("SOURCES_DIR", "/etc/pve/priv/pvebakery/sources")   # where credentials go (tests: elsewhere)
PVEBAKERY = config.env("REMOTE_PVEBAKERY", "/usr/local/sbin/pvebakery")      # pvebakery on another node
OP_TOKEN = "op-token"
CREDENTIAL_MAX = 64 * 1024
VERSION_TIMEOUT = 20


class TooMuch(Exception):
    pass


def is_root():
    return os.geteuid() == 0


def _err(text):
    print(f"{config.LOG_PREFIX}: {text}", file=sys.stderr)


def provider(spec):
    """"op", "aws", "command" or "file": which reference wrapper a source runs, by its command's name."""
    if spec.get("type") == "file":
        return "file"
    name = re.sub(r"\.(sh|py)$", "", os.path.basename((spec.get("argv") or [""])[0]))   # the examples/ copy too
    return {"pvebakery-op": "op", "pvebakery-aws": "aws"}.get(name, "command")


def _op_token(spec):
    return (spec.get("env") or {}).get("PVEBAKERY_OP_TOKEN_FILE") or os.path.join(SOURCES_DIR, OP_TOKEN)


# ---- set-credential ------------------------------------------------------------------------------------------------

def credential_path(source, name):
    """Where <source>'s credential goes: SOURCES_DIR/<name> when --file gives one, else a 1Password source's token
    file (pvebakery-op's PVEBAKERY_OP_TOKEN_FILE, else its default), which is also what a source named op that isn't
    in pvebakery.yaml yet gets. Returns (path, None) or (None, why)."""
    spec = config.SECRET_SOURCES.get(source)
    if name:
        if name.startswith("/"):
            path = os.path.normpath(name)
        else:
            path = os.path.normpath(os.path.join(SOURCES_DIR, name))
        if not path.startswith(SOURCES_DIR.rstrip("/") + "/"):
            return None, f"--file {name}: not in {SOURCES_DIR}, where a source's credential goes"
        return path, None
    if spec is None and source != "op":
        return None, (f"secret source {source}: not in pvebakery.yaml's secrets.sources, and not op: name the file "
                      f"with --file (in {SOURCES_DIR})")
    if spec is not None and provider(spec) != "op":
        return None, f"secret source {source}: its credential's file isn't known here: name it with --file"
    path = os.path.normpath(_op_token(spec or {}))
    if not path.startswith(SOURCES_DIR.rstrip("/") + "/"):
        return None, (f"secret source {source}: its token file {path} isn't in {SOURCES_DIR}: set-credential writes "
                      "only there")
    return path, None


def _read_credential(interactive, prompt):
    """The credential as bytes: from a prompt that doesn't echo (a terminal), else stdin to its end. One trailing
    newline (or CRLF) is dropped from a one-line value, as typed or piped; a value of several lines (a PEM key) is kept
    as it is. None when nothing was given."""
    if interactive:
        import getpass
        try:
            raw = getpass.getpass(prompt).encode("utf-8")
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return None
    else:
        raw = sys.stdin.buffer.read(CREDENTIAL_MAX + 1)
        if len(raw) > CREDENTIAL_MAX:
            raise TooMuch(f"more than {CREDENTIAL_MAX // 1024} KiB")
    body = raw[:-2] if raw.endswith(b"\r\n") else raw[:-1] if raw.endswith(b"\n") else raw
    if b"\n" not in body:
        raw = body
    return raw or None


def write_credential(path, data):
    """<data> to <path>, root-only (0600; /etc/pve/priv is root-only whatever the mode), atomically: a file beside it,
    flushed to disk, then renamed over it, so a reader sees the old credential or the new one, never part of one.
    Each directory it needs is made root-only (0700) when it isn't there. The file is mkstemp's, 0600 from the start
    (no chmod: pmxcfs takes only the modes it expects)."""
    d = os.path.dirname(path)
    missing = []
    while d and not os.path.isdir(d):
        missing.append(d)
        d = os.path.dirname(d)
    for m in reversed(missing):
        os.mkdir(m, 0o700)
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".new", dir=d)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def set_credential(source, name=None, interactive=None):
    """pvebakery secret-source set-credential: 0 written, 1 not (nothing given, or it couldn't be written: the old
    credential, if any, unchanged), 2 a wrong call."""
    if not is_root():
        _err("secret-source set-credential: run it as root (the credential is root's, in /etc/pve/priv)")
        return 2
    path, why = credential_path(source, name)
    if why:
        _err(why)
        return 2
    if interactive is None:
        interactive = sys.stdin.isatty()
    if interactive and name:
        # The prompt takes one line: the rest of a pasted key (a PEM) would go to the shell, run and kept in its
        # history. A file named with --file comes on stdin.
        _err(f"secret source {source}: --file takes the credential on stdin, not at a prompt (a key of several "
             f"lines would end up in your shell): pvebakery secret-source set-credential {source} --file {name} "
             "< FILE")
        return 2
    try:
        data = _read_credential(interactive, f"{source}'s credential for {path}, one line (not shown): ")
    except TooMuch as e:
        _err(f"secret source {source}: not written: {e}")
        return 1
    except (OSError, ValueError) as e:   # never e's text: a UnicodeError quotes the input
        _err(f"secret source {source}: not written ({type(e).__name__})")
        return 1
    if data is None:
        _err(f"secret source {source}: nothing given: {path} left as it was")
        return 1
    try:
        write_credential(path, data)
    except OSError as e:   # e's text names the path and the errno, never the data
        _err(f"secret source {source}: {path} not written ({e.strerror or type(e).__name__}): left as it was. "
             "Is the cluster quorate? /etc/pve is read-only without quorum")
        return 1
    del data
    where = "on every node at once (the cluster filesystem)" if path.startswith("/etc/pve/") else "on this node"
    print(f"{config.LOG_PREFIX}: secret source {source}: credential written to {path}, root-only, {where}; not shown")
    return 0


# ---- check, on one node ------------------------------------------------------------------------------------------

def _clean(text, limit=80):
    """One line of a CLI's version output, printable characters only, cut to <limit>."""
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return re.sub(r"[^\x20-\x7e]", "?", line)[:limit]


def _which(cmd, env):
    if "/" in cmd:
        return cmd if os.path.isfile(cmd) and os.access(cmd, os.X_OK) else None
    return shutil.which(cmd, path=env["PATH"])


def cli_version(label, cmd, args, env):
    """{"cli", "path", "version"} or {"cli", "problem"}: <cmd> found on the source's PATH and asked its version."""
    path = _which(cmd, env)
    if path is None:
        return {"cli": label, "problem": f"{cmd} not found (PATH {env['PATH']})"}
    try:
        p = subprocess.run([path, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           env=env, cwd="/", timeout=VERSION_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"cli": label, "path": path, "problem": f"{' '.join([cmd, *args])} failed ({type(e).__name__})"}
    if p.returncode != 0:
        return {"cli": label, "path": path, "problem": f"{' '.join([cmd, *args])} exit {p.returncode}"}
    return {"cli": label, "path": path, "version": _clean(p.stdout or p.stderr) or "(no version printed)"}


def readable(path):
    """None when <path> is a non-empty regular file this process can open, else why not. Opened, never read (an AWS
    config file is read too, but by _aws_process, for its credential_process paths only)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return "not there"
    except OSError as e:
        return f"can't be opened ({e.strerror or type(e).__name__})"
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode):
        return "not a file"
    if st.st_size == 0:
        return "empty"
    return None


def _aws_process(conf):
    """The words of each credential_process line in the AWS config file <conf> (its paths, never anything else of
    it): [] when there's none or it can't be read."""
    try:
        with open(conf, encoding="utf-8", errors="replace") as f:
            text = f.read(CREDENTIAL_MAX)
    except OSError:
        return []
    out = []
    for m in re.finditer(r"(?m)^\s*credential_process\s*=\s*(.+)$", text):
        try:
            out.append(shlex.split(m.group(1)))
        except ValueError:
            continue
    return out


def check_source(name, spec, ref=None, guest=None):
    """One source on this node: {"source", "provider", "cli": [...], "credential": [...], "ref": {...}, "ok"}."""
    kind = provider(spec)
    env = dict(secretsrc.SOURCE_ENV, **(spec.get("env") or {}))
    clis, creds = [], []
    if kind == "file":
        creds.append(spec.get("path") or "")
    else:
        argv0 = spec["argv"][0]
        if _which(argv0, env) is None:
            clis.append({"cli": "command", "problem": f"{argv0} not found or not executable"})
        if kind == "op":
            clis.append(cli_version("op", env.get("PVEBAKERY_OP_CLI") or "op", ["--version"], env))
            creds.append(_op_token(spec))
        elif kind == "aws":
            clis.append(cli_version("aws", env.get("PVEBAKERY_AWS_CLI") or "aws", ["--version"], env))
            conf = env.get("AWS_CONFIG_FILE")
            if conf:
                creds.append(conf)
                for words in _aws_process(conf):
                    # Only AWS's own helper is asked its version: any other credential_process may print the
                    # credentials whatever its arguments, so it's only looked for
                    if words and os.path.basename(words[0]) == "aws_signing_helper":
                        clis.append(cli_version("aws_signing_helper", words[0], ["version"], env))
                    elif words:
                        clis.append({"cli": os.path.basename(words[0]), "path": words[0],
                                     "version": "(credential_process: not run)"} if _which(words[0], env) else
                                    {"cli": os.path.basename(words[0]),
                                     "problem": f"{words[0]} not found or not executable"})
                    for opt in ("--certificate", "--private-key"):
                        if opt in words[:-1]:
                            creds.append(words[words.index(opt) + 1])
            else:   # the CLI's own search: ~/.aws, the environment
                creds.append(os.path.join(env["HOME"], ".aws", "config"))
        else:
            # The env values a credential's file would be in: a credential-like name (TOKEN, KEY…) and one absolute
            # path, so PATH-like lists, HOME and the like aren't taken for one
            creds += [v for k, v in (spec.get("env") or {}).items()
                      if config.SECRET_ENV_CREDENTIAL.search(k) and v.startswith("/") and ":" not in v]
    cred = [{"path": p, "problem": readable(p)} for p in dict.fromkeys(creds)]
    r = {"ref": ref, "status": "not tried", "line": ""}
    if ref:   # check() refused a {guest} source's ref without --guest
        lines = []
        rc = secretsrc.try_source(name, ref, guest, out=lines.append, err=lines.append)
        r.update(status={0: "ok", secretsrc.EX_TEMPFAIL: "temporary"}.get(rc, "permanent"), line="; ".join(lines))
    ok = (not any("problem" in c for c in clis) and not any(c["problem"] for c in cred)
          and r["status"] in ("ok", "not tried"))
    return {"source": name, "provider": kind, "cli": clis, "credential": cred, "ref": r, "ok": ok}


def check_here(names, refs, guest=None):
    return [check_source(n, config.SECRET_SOURCES[n], refs.get(n), guest) for n in names]


# ---- check, on every node that can be the runner ------------------------------------------------------------------

def runner_nodes():
    """(nodes to check, nodes skipped as offline, why these): runner.node alone when it's set, else every online
    node (runner.check, or no runner yet: any node may become it)."""
    if config.RUNNER_NODE:
        return [config.RUNNER_NODE], [], f"runner.node is {config.RUNNER_NODE}"
    online, offline = pve.online_nodes()
    why = "runner.check: any node can be the runner" if config.RUNNER_CHECK else \
        "no runner set yet: any node can be the runner"
    return online, offline, why


def check_remote(node, names, refs, guest, timeout):
    """check_here on <node>, over the cluster's root SSH: (results, None) or (None, why)."""
    words = [PVEBAKERY]
    conf = config.CONFIG_FILE
    if conf and not config.is_default(conf):
        words += ["--config", os.path.abspath(conf)]
    words += ["secret-source", "check", "--this-node", "--json"]
    for n, r in refs.items():
        words += ["--ref", f"{n}={r}"]
    if guest:
        words += ["--guest", guest]
    words += ["--", *names]
    try:
        p = subprocess.run(pve.node_ssh(node, f"root@{node}", shlex.join(words)), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"no answer in {timeout} s"
    if p.returncode == 255:
        return None, "unreachable: no root SSH to it"
    try:
        got = json.loads(p.stdout)
        if not isinstance(got, list):
            raise ValueError
        return got, None
    except ValueError:
        tail = _clean(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "", 200)
        if "invalid choice" in p.stderr or "unrecognized arguments" in p.stderr:
            return None, ("its pvebakery has no secret-source check: install this release there "
                          "(pvebakery install-nodes)")
        return None, f"pvebakery there exit {p.returncode}" + (f": {tail}" if tail else "")


def render(res):
    """The lines for one node's results."""
    out = []
    for s in res:
        out.append(f"  {s['source']} ({s['provider']}): {'ok' if s['ok'] else 'PROBLEM'}")
        for c in s["cli"]:
            if "problem" in c:
                out.append(f"    cli         {c['cli']}: {c['problem']}")
            else:
                out.append(f"    cli         {c['cli']} {c['version']} ({c['path']})")
        for c in s["credential"]:
            out.append(f"    credential  {c['path']}: {c['problem'] or 'readable, not empty (not shown)'}")
        r = s["ref"]
        if r["ref"] is None:
            out.append("    ref         not tried: give --ref SOURCE=REF")
        else:
            out.append(f"    ref         {r['status']}: {r['line']}" if r["line"] else f"    ref         {r['status']}")
    return out


def check(names=(), refs=(), guest=None, this_node=False, as_json=False):
    """pvebakery secret-source check: 0 every source fine on every node that can be the runner, 1 a problem (or a
    node that couldn't be checked), 2 a wrong call."""
    if not is_root():
        _err("secret-source check: run it as root (the credentials are root's, and so is the cluster's SSH)")
        return 2
    names = list(names) or sorted(config.SECRET_SOURCES)
    unknown = [n for n in names if n not in config.SECRET_SOURCES]
    if unknown:
        known = ", ".join(sorted(config.SECRET_SOURCES)) or "none"
        _err(f"secret source {', '.join(unknown)}: not in pvebakery.yaml's secrets.sources (known: {known})")
        return 2
    ref_map = {}
    for r in refs:
        n, sep, ref = r.partition("=")
        if not sep or not ref or n not in names:
            _err(f"--ref {r}: SOURCE=REF, for a source being checked ({', '.join(names) or 'none'})")
            return 2
        ref_map[n] = ref
        if not guest and any("{guest}" in a for a in config.SECRET_SOURCES[n].get("argv") or ()):
            _err(f"secret source {n}: its argv has {{guest}}: give --guest <launch template> with its --ref")
            return 2
    if not names:
        print(f"{config.LOG_PREFIX}: no secrets.sources in pvebakery.yaml: nothing to check")
        return 0

    # A stop or a dropped ssh session unwinds, so a ref read's whole process group is killed (as secret-source test)
    def unwind(signum, frame):
        raise SystemExit(128 + signum)
    previous = {s: signal.signal(s, unwind) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        if this_node:
            res = check_here(names, ref_map, guest)
            if as_json:
                print(json.dumps(res))
            else:
                print("\n".join(render(res)))
            return 0 if all(s["ok"] for s in res) else 1
        return _check_cluster(names, ref_map, guest)
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


def _check_cluster(names, refs, guest):
    me = pve.here()
    try:
        nodes, offline, why = runner_nodes()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
        _err(f"can't list the cluster's nodes (pvesh get /nodes): {e}")
        return 1
    timeout = 60 + sum(secretsrc._source_timeout(config.SECRET_SOURCES[n]) for n in names if n in refs)
    print(f"Secret sources on each node that can be the runner ({why}). Never a value or a credential; a ref is read "
          "once per node, against the provider's rate limits.")
    bad = []
    for node in nodes:
        if node == me:
            res, fail = check_here(names, refs, guest), None
        else:
            res, fail = check_remote(node, names, refs, guest, timeout)
        print(f"== {node}{' (this node)' if node == me else ''}")
        if not fail:
            try:   # another node's answer, of the shape its release gives
                lines, ok = render(res), all(s["ok"] for s in res)
            except (KeyError, TypeError, AttributeError):
                fail = "an answer of another shape (another release? pvebakery install-nodes)"
        if fail:
            print(f"  not checked: {fail}")
            bad.append(node)
            continue
        print("\n".join(lines))
        if not ok:
            bad.append(node)
    for node in offline:
        print(f"== {node}\n  offline: not checked; run this again once it's back")
    if bad:
        print(f"{config.LOG_PREFIX}: secret-source check: PROBLEMS on {', '.join(bad)} (above)", file=sys.stderr)
        return 1
    print(f"{config.LOG_PREFIX}: secret-source check: every source fine on {', '.join(nodes)}")
    return 0
