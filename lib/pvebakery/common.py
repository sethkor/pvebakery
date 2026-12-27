"""pvebakery.common: what every part shares: notifications (slack()), JSON state files, tail().

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import hashlib
import json
import os
import re
import selectors
import subprocess
import sys
import threading
import time
import urllib.request

from pvebakery import config

# Notifications (slack()): notify.backend, and for slack the webhook files in WEBHOOKS
NOTIFY = config.CFG["notify.backend"]
WEBHOOKS = config.CFG["notify.slack.dir"]
WEBHOOK_FILE = config.CFG["notify.slack.webhook_file"]
ALERTS_WEBHOOK_FILE = config.CFG["notify.slack.alerts_webhook_file"]
NOTIFY_COMMAND = tuple(config.CFG["notify.command"] or ())


OUTPUT_MAX = 64 << 20   # bytes of stdout plus stderr kept from a command run inside an instance or a guest


def run_capped(argv, input, timeout, limit=OUTPUT_MAX):
    """subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout), but keeping at most <limit>
    bytes of output: what runs inside a build instance or a guest isn't trusted, and mustn't fill the runner's memory.
    Past the limit the command is killed and its CompletedProcess has returncode -9 and a stderr line that says so.
    Raises TimeoutExpired (with the output so far) as subprocess.run does, and UnicodeEncodeError before anything
    runs if <input> isn't encodable (an empty input would run an empty script, which succeeds). Unlike text=True, the
    output is decoded as UTF-8 with errors replaced and newlines left as they are (a CRLF stays a CRLF)."""
    data = (input or "").encode()   # here, not in the thread: a failure must stop the command, not empty its input
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def feed():
        try:
            p.stdin.write(data)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                p.stdin.close()
            except OSError:
                pass
    threading.Thread(target=feed, daemon=True).start()
    out = {p.stdout: bytearray(), p.stderr: bytearray()}
    sel = selectors.DefaultSelector()
    for f in out:
        sel.register(f, selectors.EVENT_READ)
    end, over = time.monotonic() + timeout, False
    try:
        while sel.get_map() and not over:
            left = end - time.monotonic()
            if left <= 0:
                p.kill()
                p.wait()
                raise subprocess.TimeoutExpired(argv, timeout, output=bytes(out[p.stdout]), stderr=bytes(out[p.stderr]))
            for key, _ in sel.select(min(left, 1)):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                out[key.fileobj] += chunk
                if sum(map(len, out.values())) > limit:
                    over = True
                    break
        if over:
            p.kill()
        try:
            p.wait(timeout=max(1, end - time.monotonic()))
        except subprocess.TimeoutExpired:   # its output closed, but it runs on: killed, as subprocess.run would
            p.kill()
            p.wait()
            raise subprocess.TimeoutExpired(argv, timeout, output=bytes(out[p.stdout]),
                                            stderr=bytes(out[p.stderr])) from None
    except BaseException:   # anything else (a stop's BuildFailed from a signal handler): the child dies with it
        if p.poll() is None:
            p.kill()
            p.wait()
        raise
    finally:
        sel.close()
        p.stdout.close()
        p.stderr.close()
    dec = lambda b: bytes(b).decode("utf-8", "replace")
    if over:
        return subprocess.CompletedProcess(argv, -9, dec(out[p.stdout][:limit]),
                                           dec(out[p.stderr][-4096:]) + f"\noutput over {limit} bytes: cut off\n")
    return subprocess.CompletedProcess(argv, p.returncode, dec(out[p.stdout]), dec(out[p.stderr]))


def tail(text, n=8):
    return "\n".join((text or "").strip().splitlines()[-n:])


def before_tail(text, n):
    """The lines of <text> that tail(text, n) leaves out: what a caller logs beside a notification that has the rest."""
    return "\n".join((text or "").strip().splitlines()[:-n])


def digest(path, algo="sha512"):
    """<path>'s hex digest under <algo> (a hashlib name: sha512, sha256)."""
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha512(path):
    return digest(path, "sha512")


def journal(text):
    """<text> on stderr, which systemd puts in the journal. Never raises: stderr may be closed, or a pipe nobody reads
    (RuntimeError: a signal handler's line in the middle of another's)."""
    try:
        print(f"{config.LOG_PREFIX}: {text}", file=sys.stderr)
    except (OSError, ValueError, RuntimeError):
        pass


def slack(text, alert):
    """A notification (notify.backend; returns whether it went). Whatever the backend, its text goes to the journal
    first (journal(), as given), so a caller doesn't log the same line itself. slack: an alert goes to the alerts
    webhook (ALERTS_WEBHOOK_FILE, falling back to the routine one), anything else to the routine notifications webhook
    (WEBHOOK_FILE); both files must be on every node that runs a job. command: NOTIFY_COMMAND with {"level", "text"}
    as JSON on stdin, exit 0. none: the journal only. Never raises: a Slack outage mustn't fail a build."""
    journal(text)
    text = re.sub(r"[<>]|@(?=\w)", "", text)   # no mentions or links; callers strip ``` from build output
    if NOTIFY == "none":
        return False
    if NOTIFY == "command":
        try:
            p = subprocess.run(list(NOTIFY_COMMAND), input=json.dumps({"level": "alert" if alert else "info",
                                                                       "text": text}),
                               capture_output=True, text=True, timeout=config.TIMEOUT)
            if p.returncode == 0:
                return True
            journal(f"notify: {NOTIFY_COMMAND[0]}: exit {p.returncode}: {tail(p.stderr, 1)}")
        except Exception as e:   # give up quietly
            journal(f"notify: {NOTIFY_COMMAND[0]}: {type(e).__name__}: {e}")
        return False
    files = [ALERTS_WEBHOOK_FILE, WEBHOOK_FILE] if alert and ALERTS_WEBHOOK_FILE else [WEBHOOK_FILE]
    for name in files:
        try:
            with open(os.path.join(WEBHOOKS, name), encoding="utf-8") as f:
                m = re.search(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+", f.read())
            if not m:
                continue
            req = urllib.request.Request(m.group(0), data=json.dumps({"text": text}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=20).read()
            return True
        except Exception as e:   # try the next file, then give up quietly
            journal(f"slack: {name}: {type(e).__name__}: {e}")
    return False


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def load_json(path):
    """The JSON object in <path>; no file: {} (a first run). Raises ValueError when it isn't JSON, or is JSON but not an
    object: read as empty, a damaged guests.json would say no guest was ever made."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(d, dict):   # a ValueError, as for a file that isn't JSON: callers handle both as one
        raise ValueError(f"{path}: expected a JSON object, not {type(d).__name__}")   # noqa: TRY004
    return d


def release():
    """The release this copy of pvebakery is: the VERSION file beside lib/, or "unknown". Between releases main keeps
    the last release's number (CONTRIBUTING.md, "Releasing"), so a checkout of a later commit reads as that release."""
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                               "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"
