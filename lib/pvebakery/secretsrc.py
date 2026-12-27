"""pvebakery.secretsrc: a launch template's secrets, read once per launch or refresh, before anything about its guest
changes.

read_secrets() reads every entry of a template's `secrets` into {name in the guest: value}: a name in secrets.dir or
{from, as} from its file, {source, ref, as} from a secret source (pvebakery.yaml's secrets.sources: a `command`, or a
`file` for testing). launch.refresh, launch_ct and refresh_ct call it on each path just before its first change to a
guest (a two-slots slot's retire or destroy, a same-identity VM's create or swap marker, a container's create or swap
marker), after any return that changes nothing, and hand the values to the guest object (Guest.values), whose
push_secrets and push_identity write them. So a secret that can't be read fails the launch or refresh with the guest
that runs now untouched, rather than after its stop. (Not `resolve`: the tests patch every module's `resolve`.)

Values are only ever held in memory: never written to disk on the node, logged or put into an error, nor their length.
An error names the secret, its source and ref, never a value, a command's output or an exception's text: everything
raised inside is caught here and turned into that (a stop's BuildFailed passes through).

A run (refresh_all) keeps its reads on its log object (SourceRun): each (source, ref) is read once a run (per guest
too, for a command whose argv has {guest}), and a source that fails temporarily (exit 75, a timeout) isn't run again
in that run: its other refs fail at once, so 40 refs behind a host that's down take one timeout, not 40. At the end
(report_sources) each source used gets a journal line and a metrics.jsonl line, and a temporary failure a ⚠️ once a
day per source naming the guests it blocked (and, after warn.source_down_days, since when it's been down). Anything
unexpected while a source is read is a permanent failure naming its type. A permanent failure is the guest's ⚠️ once
a day (launch.refresh_one).

A name used from another of pvebakery's modules is read as that module's attribute (guest.SECRETS_DIR,
config.SECRET_SOURCES) at each call, which is where tests patch it.
"""
import copy
import os
import selectors
import signal
import stat
import subprocess
import sys
import syslog
import time

import yaml

from pvebakery import cluster, common, config, guest, instance, pipeline, schedule, schema, times

SECRET_VALUE_MAX = 60 * 1024   # bytes of a value from a source; secrets.dir files aren't capped
SECRET_FILE_MAX = 1024 * 1024  # bytes of a file source
EX_TEMPFAIL = 75               # a command's "try again": the manager unreachable or rate-limited
SOURCE_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
              "LANG": "C.UTF-8"}
STDERR_KEEP = 16 * 1024        # bytes of a command's stderr kept (its last lines go to the journal)
LEFT_QUIET = 2   # seconds without output, once a command has ended, before a child still holding its output is ignored


class SecretUnavailable(instance.BuildFailed):
    """A {source, ref, as} secret that couldn't be read: nothing about the guest changed. temporary: the source said
    try again (exit 75), timed out, or was skipped as down; else permanent (the ref wrong, revoked or unreadable).
    Never held, never a ❌: retried each run (a build's testSecrets: a temporary failure after a 6 h back-off, a
    permanent one when an input changes), a ⚠️ once a day (per source if temporary, per guest or pipeline if not)."""

    def __init__(self, lt_name, name, source, ref, why, temporary, build=False):
        # build: a pipeline's testSecrets, read before any instance is made (read_testsecrets): a setup step, which
        # a temporary failure backs off (config.BACKOFF_STEPS)
        super().__init__(*(("setup", "test secrets source") if build else ("refresh", "secret source")),
                         f"{lt_name}: secret {name}: source {source}, ref {ref}: {why}; "
                         + ("nothing made" if build else "nothing changed"))
        self.source, self.temporary = source, temporary


class _Failed(Exception):
    """Inside this module only: a source's read failed (<why>, already safe to show)."""

    def __init__(self, why, temporary=False):
        super().__init__(why)
        self.why, self.temporary = why, temporary


class SourceRun:
    """One run's reads, kept on its log object (source_run): values by (source, ref[, guest]), failures likewise,
    the sources found down, and what report_sources says at the end. Dropped with the log."""

    def __init__(self):
        self.memo = {}       # key -> value or _Failed
        self.down = set()    # sources that failed temporarily: not run again this run
        self.stats = {}      # source -> {"refs", "failed", "temporary", "seconds"}
        self.blocked = {}    # source -> {template names, or "pipeline <name>"} a temporary failure stopped
        self.file_used = {}  # template name -> {file sources} its secrets came from
        self.read_ok = set()  # daily.json keys (secret:<template>, test-secrets:<pipeline>) whose secrets were all
        # read: their ⚠️ may post again


def source_run(log):
    """<log>'s SourceRun, made on first use."""
    run = getattr(log, "secret_run", None)
    if run is None:
        run = log.secret_run = SourceRun()
    return run


def read_secrets(lt, log):
    """{name in the guest: value} for each of <lt>'s `secrets`, read now. Raises BuildFailed("refresh", "secrets")
    naming the first file that can't be read (missing, unreadable, not UTF-8), or SecretUnavailable for a source that
    can't, before anything has changed."""
    values = {}
    for s in lt.get("secrets") or []:
        entry = schema.secret_source(s)
        name = entry[-1] if entry else "?"
        try:
            if entry is None:   # check refuses it: a tree changed under a running pvebakery
                raise instance.BuildFailed("refresh", "secrets", f"{lt['name']}: a secrets entry that isn't one; "
                                                                 f"nothing changed")
            if entry[0] == "file":
                values[name] = _read_file(lt, entry[1], name)
            else:
                values[name] = _read_source(lt, entry[1], entry[2], name, log)
        except instance.BuildFailed:   # ours, already safe; or a stop's, which must pass
            raise
        except Exception as e:   # anything else: its type only, never its text (it may quote a value)
            raise instance.BuildFailed("refresh", "secrets", f"{lt['name']}: secret {name}: not read "
                                       f"({type(e).__name__}); nothing changed") from None
    if values:
        log.line(f"{lt['name']}: {len(values)} secret{'s' if len(values) != 1 else ''} read")
    if getattr(log, "secret_run", None):
        log.secret_run.read_ok.add(f"secret:{lt['name']}")
    return values


def read_testsecrets(p, name, guest_name, log):
    """{name in the test instance: value} for pipeline <name>'s (<p>'s) {source, ref, as} testSecrets, read now, as a
    launch template's are (the runner, this run's memo, the sanitised errors; {guest} is <guest_name>, the test
    instance's). Its file entries are pipeline.build's. Raises SecretUnavailable (setup, test secrets source) naming
    the first that can't be read, before any instance is made."""
    who = {"name": f"pipeline {name}"}
    values = {}
    for s in p.get("testSecrets") or []:
        entry = schema.testsecret_entry(s)
        if not entry or entry[0] != "source":
            continue
        try:
            values[entry[3]] = _read_source(who, entry[1], entry[2], entry[3], log, guest_name, build=True)
        except instance.BuildFailed:   # ours, already safe; or a stop's, which must pass
            raise
        except Exception as e:   # anything else: its type only, never its text (it may quote a value)
            raise SecretUnavailable(who["name"], entry[3], entry[1], entry[2], f"not read ({type(e).__name__})",
                                    False, build=True) from None
    if values:
        log.line(f"{who['name']}: {len(values)} test secret{'s' if len(values) != 1 else ''} from sources read")
    source_run(log).read_ok.add(f"test-secrets:{name}")
    return values


def _read_file(lt, src, name):
    path = os.path.join(guest.SECRETS_DIR, src)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:   # the type only: a decode error's text quotes the bytes it met
        raise instance.BuildFailed("refresh", "secrets", f"{lt['name']}: secret {name}: {path} not read "
                                   f"({type(e).__name__}); nothing changed") from None


def _read_source(lt, source, ref, name, log, guest_name=None, build=False):
    """The value of <ref> from <source> for <lt>'s secret <name>: from this run's memo, else read now. {guest} is
    <guest_name>, else <lt>'s name; build: a pipeline's testSecrets (SecretUnavailable's step)."""
    run = source_run(log)
    spec = config.SECRET_SOURCES.get(source)
    per_guest = bool(spec) and any("{guest}" in a for a in spec.get("argv") or ())
    guest_name = guest_name or lt["name"]
    key = (source, ref, guest_name if per_guest else None)
    if key not in run.memo:
        st = run.stats.setdefault(source, {"refs": 0, "failed": 0, "temporary": 0, "seconds": 0.0})
        st["refs"] += 1
        t = time.monotonic()
        try:
            if spec is None:
                raise _Failed("not in pvebakery.yaml's secrets.sources")
            if source in run.down:
                raise _Failed("skipped: it didn't answer earlier in this run", temporary=True)
            run.memo[key] = _source_value(source, spec, ref, guest_name, log)
        except instance.BuildFailed:   # a stop (pipeline.stopped's SIGTERM): it must end the run, never be kept
            raise
        except Exception as e:   # _Failed, or anything unexpected: its type only, counted and kept like any other
            f = e if isinstance(e, _Failed) else _Failed(f"not read ({type(e).__name__})")
            f.__traceback__ = None   # its frames may hold the output: nothing of a read outlives it
            run.memo[key] = f
            st["failed"] += 1
            if f.temporary:
                st["temporary"] += 1
                run.down.add(source)
        finally:
            st["seconds"] += time.monotonic() - t
    got = run.memo[key]
    if isinstance(got, _Failed):
        if got.temporary:
            run.blocked.setdefault(source, set()).add(lt["name"])
        log.line(f"{lt['name']}: secret {name} not resolved ({source}, ref {ref}): {got.why}")
        raise SecretUnavailable(lt["name"], name, source, ref, got.why, got.temporary, build=build)
    if spec["type"] == "file":
        run.file_used.setdefault(lt["name"], set()).add(source)
        log.line(f"{lt['name']}: secret {name} from file source {source} (testing only)")
    else:
        log.line(f"{lt['name']}: secret {name} resolved ({source})")
    return got


def _source_value(source, spec, ref, guest_name, log):
    """One read of <ref> from <source> (its <spec>), no memo: what a resolve runs and secret-source test reports.
    Raises _Failed."""
    if schema.secret_ref_problem(ref):
        raise _Failed(f"the ref {schema.secret_ref_problem(ref)}")
    if spec["type"] == "file":
        return _file_value(spec, ref)
    return _command_value(source, spec, ref, guest_name, log)


def _checked_value(raw):
    """<raw> (bytes) as a value: non-empty, at most SECRET_VALUE_MAX bytes, strictly UTF-8, taken verbatim."""
    if not raw:
        raise _Failed("empty output")
    if len(raw) > SECRET_VALUE_MAX:
        raise _Failed(f"more than {SECRET_VALUE_MAX // 1024} KiB")
    try:
        return raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise _Failed("not UTF-8") from None


def _command_value(source, spec, ref, guest_name, log):
    """A command source's value for <ref>: its argv with {ref} and {guest} filled in one pass ({ref} is always a
    whole argument, so a ref holding the text {guest} stays as it is), run with no shell in a new session, a fixed
    environment plus the source's env, stdin /dev/null, in /. The command's own exit is the answer: a child it left
    with its output open is waited for only while it still writes (LEFT_QUIET). Whatever happens its whole process
    group is killed at the end, so a wrapper's child never outlives it. stderr's last 3 lines go to the journal, never
    anywhere else."""
    argv = [ref if a == "{ref}" else a.replace("{guest}", guest_name) for a in spec["argv"]]
    sel = selectors.DefaultSelector()   # before the command: nothing can fail between its start and the try below
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             cwd="/", env=dict(SOURCE_ENV, **(spec.get("env") or {})), start_new_session=True)
    except OSError as e:
        sel.close()
        raise _Failed(f"{spec['argv'][0]} not run ({type(e).__name__})") from None
    out, err = bytearray(), bytearray()
    timeout = _source_timeout(spec)
    end, why = time.monotonic() + timeout, None
    quiet = None   # since when the command has ended and nothing more has come
    try:
        sel.register(p.stdout, selectors.EVENT_READ, out)
        sel.register(p.stderr, selectors.EVENT_READ, err)
        while why is None:
            now = time.monotonic()
            if quiet is None and _ended(p):
                quiet = now   # what it wrote itself is in the pipes by now
                end = max(end, now + LEFT_QUIET)   # it answered in time: a silent child doesn't make that a timeout
            if quiet is not None and (not sel.get_map() or now - quiet >= LEFT_QUIET):
                break
            if now >= end:   # still running, or a child of it still writing: no whole value yet
                why = "timeout"
                break
            if not sel.get_map():   # it closed its output, and runs on
                time.sleep(min(end - now, 0.05))
                continue
            ready = sel.select(min(end - now, 0.2))
            if ready and quiet is not None:
                quiet = time.monotonic()
            for k, _ in ready:
                chunk = os.read(k.fd, 65536)
                if not chunk:
                    sel.unregister(k.fileobj)
                    continue
                k.data.extend(chunk)
                if k.data is err and len(err) > STDERR_KEEP:
                    del err[:-STDERR_KEEP]
                if len(out) > SECRET_VALUE_MAX:
                    why = "too much"
                    break
    finally:
        _kill_group(p)   # whatever happened: nothing it started outlives it
        sel.close()
        p.stdout.close()
        p.stderr.close()
    for line in err.decode("utf-8", "replace").strip().splitlines()[-3:]:
        log.journal_line(f"secret source {source}: {line}")   # never a build's run.log
    if why == "timeout":
        raise _Failed(f"no answer in {timeout} s", temporary=True)
    if why == "too much":
        raise _Failed(f"more than {SECRET_VALUE_MAX // 1024} KiB")
    if p.returncode == EX_TEMPFAIL:
        raise _Failed(f"exit {EX_TEMPFAIL} (try again); the journal has its stderr", temporary=True)
    if p.returncode != 0:
        raise _Failed(f"exit {p.returncode}; the journal has its stderr" if p.returncode > 0
                      else f"killed by signal {-p.returncode}")
    return _checked_value(bytes(out))


def _source_timeout(spec):
    """A command source's timeout in seconds: its own, else secrets.timeout."""
    return spec.get("timeout") or config.SECRET_TIMEOUT


def _ended(p):
    """Whether <p> has ended, leaving it for _kill_group to reap."""
    try:
        return os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:   # reaped already: nothing here does that
        return True


def _kill_group(p):
    """SIGKILL <p>'s process group (its own session's), then reap <p>: in that order, since once it's reaped its pid,
    which is the group's id, may be another process's."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _file_value(spec, ref):
    """A file source's value for <ref>: the file is read on every resolve (an edit is a rotation), loaded as
    pvebakery.yaml is (one document, no aliases, no key twice, at most 1 MiB), and refused if group or others have
    any access to it. Every failure is permanent; a parse error gives the line only, never the YAML error's text (it
    quotes the line, which can be a value)."""
    path = spec["path"]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise _Failed(f"{path} not read ({type(e).__name__})") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise _Failed(f"{path} isn't a file")
        if st.st_mode & 0o077:
            raise _Failed(f"{path} is open to group or others: chmod 600 it")
        data = f.read(SECRET_FILE_MAX + 1)
    if len(data) > SECRET_FILE_MAX:
        raise _Failed(f"{path} is over {SECRET_FILE_MAX // 1024 // 1024} MiB")
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise _Failed(f"{path} isn't UTF-8") from None
    try:
        loader = config._ConfigLoader(text)
    except yaml.YAMLError:   # its reader checks the whole text first: a control character YAML doesn't allow
        raise _Failed(f"{path}: not YAML: a character YAML doesn't allow") from None

    def scalar(n):
        """<n>'s value if it's a scalar, else None; a tag it can't be (!!int x) is not YAML."""
        if not isinstance(n, yaml.ScalarNode):
            return None
        try:
            return loader.construct_object(n)
        except (ValueError, KeyError, AttributeError, TypeError):
            raise _Failed(f"{path}:{n.start_mark.line + 1}: not YAML: a tagged value it can't read") from None

    try:
        node = loader.get_single_node()
        if not isinstance(node, yaml.MappingNode):
            raise _Failed(f"{path} isn't a mapping of ref: value")
        found, seen = None, set()
        for kn, vn in node.value:
            k = scalar(kn)
            if not isinstance(k, str) or k in seen:
                raise _Failed(f"{path}:{kn.start_mark.line + 1}: a ref twice, or not a string")
            seen.add(k)
            if k == ref:
                found = vn
        if found is None:
            raise _Failed(f"not in {path}")
        value = scalar(found)
        if not isinstance(value, str):
            raise _Failed(f"{path}:{found.start_mark.line + 1}: its value isn't a string")
        if not value:
            raise _Failed(f"{path}:{found.start_mark.line + 1}: an empty value")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise _Failed(f"{path}:{mark.line + 1 if mark else '?'}: not YAML") from None
    except RecursionError:   # PyYAML composes recursively: a few hundred nested [ or { (fuzz_file_source)
        raise _Failed(f"{path}: not YAML: nested too deeply") from None
    finally:
        loader.dispose()
    return _checked_value(value.encode("utf-8"))


def file_sources_used(log, name):
    """The file sources template <name>'s secrets came from in this run, sorted (its ✅ says they're for testing)."""
    run = getattr(log, "secret_run", None)
    return sorted(run.file_used.get(name, ())) if run else []


def report_sources(log, now):
    """At the end of a run: one journal line and one metrics.jsonl line per source used, and a ⚠️ once a day per
    source that failed temporarily, naming the guests it blocked (after warn.source_down_days, since when). Raises
    only a stop's BuildFailed: the run's guests are done."""
    run = getattr(log, "secret_run", None)
    if run is None or not run.stats:
        return
    try:
        for source, st in sorted(run.stats.items()):
            log.line(f"secret source {source}: {st['refs']} refs, {st['failed']} failed, {st['seconds']:.1f} s")
            pipeline.metrics({"event": "secret-source", "source": source, "refs": st["refs"], "failed": st["failed"],
                              "temporary": st["temporary"], "seconds": round(st["seconds"], 1),
                              "at": times.stamp(now)})
        try:
            rec = common.load_json(schedule.daily_path())
        except (OSError, ValueError) as e:
            log.line(f"secret sources: daily.json unreadable ({type(e).__name__}); a warning may post again")
            rec = {}
        before = copy.deepcopy(rec)
        for key in run.read_ok:   # read again: a later failure is news the same day
            rec.get("alerted", {}).pop(key, None)
        # When each source that's down was first found down (cleared once it answers): "since" counts from there,
        # not from its last good read, which can be long before when no guest needed it.
        down = rec.setdefault("secret_sources_down", {})
        for source in sorted(run.stats):
            if source not in run.down:
                down.pop(source, None)
                rec.get("alerted", {}).pop(f"secret-source:{source}", None)
                continue
            first = down.setdefault(source, times.stamp(now))
            since = (f" since {times.shown_time(first)}"
                     if schedule.down_long_enough(first, now) and first != times.stamp(now) else "")
            blocked = run.blocked.get(source, ())
            guests = sorted(b for b in blocked if not b.startswith("pipeline "))
            builds = sorted(b.removeprefix("pipeline ") for b in blocked if b.startswith("pipeline "))
            what = []
            if guests or not builds:
                what.append(f"{', '.join(guests) or 'no guest'} not refreshed")
            if builds:   # a build's testSecrets: a setup back-off (config.BACKOFF_STEPS)
                what.append(f"pipeline{'s' if len(builds) != 1 else ''} {', '.join(builds)} not built, retried "
                            f"after {config.BACKOFF_H} h")
            schedule.warn_once(rec, f"secret-source:{source}", now,
                               f":warning: secret source {source} unavailable{since}: "
                               + ("; ".join(what) if builds else f"{what[0]}; retried each run"))
        try:
            cluster.update_json(schedule.daily_path(), before, rec)
        except OSError as e:
            log.line(f"secret sources: daily.json not written ({type(e).__name__}); a warning may post again")
    except instance.BuildFailed:   # a stop (pipeline.stopped's SIGTERM) must end the run, as in _read_source
        raise
    except Exception as e:   # never the run's failure, and never an exception's text
        log.line(f"secret sources: not reported ({type(e).__name__})")


class _JournalLog:
    """The Log interface for secret-source test: a source's stderr lines to the journal (syslog), as a resolve's go
    there, and never to the terminal, which only gets try_source's report."""

    def line(self, text):
        syslog.syslog(syslog.LOG_INFO, text)

    journal_line = line   # pipeline.Log's


def try_source(source, ref, guest_name=None, out=print, log=None, err=None):
    """pvebakery secret-source test: read <ref> from <source> once, as a resolve would (the same checks and runner,
    no memo, nothing recorded), and report through <out> everything but the value: ok, temporary or permanent with
    the sanitised reason, the time taken against the timeout, the value's length in bytes and a warning if it ends
    in a newline. The value is dropped here, never printed, logged or written. <guest_name> fills {guest} (a source
    without it ignores it). A wrong call is said through <err> (default: stderr). Returns the exit status: 0 ok, 75
    temporary, 1 permanent, 2 the call was wrong (an unknown source, {guest} with no guest)."""
    err = err or (lambda text: print(text, file=sys.stderr))
    spec = config.SECRET_SOURCES.get(source)
    if spec is None:
        known = ", ".join(sorted(config.SECRET_SOURCES)) or "none"
        err(f"{config.LOG_PREFIX}: secret source {source}: not in pvebakery.yaml's secrets.sources (known: {known})")
        return 2
    per_guest = any("{guest}" in a for a in spec.get("argv") or ())
    if per_guest and not guest_name:
        err(f"{config.LOG_PREFIX}: secret source {source}: its argv has {{guest}}: give --guest <launch template>")
        return 2
    if spec["type"] == "file":
        what, limit = f"file source {source} (testing only)", ""
    else:
        timeout = _source_timeout(spec)
        what, limit = f"secret source {source}", f" of its {timeout} s timeout"
    t = time.monotonic()
    try:
        value = _source_value(source, spec, ref, guest_name or "", log or _JournalLog())
        size, newline = len(value.encode("utf-8")), value.endswith("\n")
        del value
        failed = None
    except instance.BuildFailed:   # a stop: never a result
        raise
    except Exception as e:   # _Failed, or anything unexpected: its type only, as a resolve reports it
        failed = e if isinstance(e, _Failed) else _Failed(f"not read ({type(e).__name__})")
        failed.__traceback__ = None   # its frames may hold the output
    took = f"{time.monotonic() - t:.1f} s{limit}"
    if failed is not None:
        kind = "temporary" if failed.temporary else "permanent"
        out(f"{what}, ref {ref}: {kind} failure after {took}: {failed.why}")
        return EX_TEMPFAIL if failed.temporary else 1
    out(f"{what}, ref {ref}: ok in {took}: a value of {size} byte{'s' if size != 1 else ''}, UTF-8, not shown")
    if newline:
        out("warning: the value ends in a newline, which the guest gets too (it's taken verbatim): have the "
            "command leave it out unless the guest's software wants it")
    return 0
