"""pvebakery.secretprints: keyed fingerprints of the secrets a guest was given, and the secret drift a refresh by name
applies.

On a successful launch or refresh, the guest's row in guests.json records `secrets: {name: fingerprint}` and
`secrets_key: <key id>` (secret_record), in the same write that records `active` and `image`. A fingerprint is
HMAC-SHA256(key, "<template>\\0<name>\\0<value>") as hex; the key is FINGERPRINT_KEY's 32 random bytes, made 0600 with
O_EXCL on first use; its id is HMAC-SHA256(key, "pvebakery fingerprint key")[:16], so a lost or replaced key is known
as such. Keyed, because guests.json gets pasted into bug reports: a plain hash of a low-entropy secret could be
guessed offline. A fingerprint and the key are never logged, notified, put into metrics or an error: only "changed" or
"unchanged" is said about a secret.

secret_drift() compares a template's secrets, read now, with the row's record: the names whose fingerprint differs, a
name added, a name recorded but no longer in the template (removed: its file would otherwise stay in the guest), and,
when the row has no record or one made with another key, every name (a refresh by name then swaps once, decision 2;
the scheduled check records a baseline instead: baseline_record). Without quorum the key can't be made nor the record
written: the refresh succeeds and the next one records it.

A name used from another of pvebakery's modules is read as that module's attribute at each call, which is where tests
patch it (FINGERPRINT_KEY here).

secrets_status() is `pvebakery secrets status`: each guest's secrets and whether it has the current value, never a
value or a fingerprint.
"""
import hashlib
import hmac
import os
import sys

from pvebakery import common, config, guest, instance, schema, secretsrc

FINGERPRINT_KEY = config.env("FINGERPRINT_KEY",
                             os.path.join(config.CFG["state.records"], "sources", ".fingerprint-key"))
FINGERPRINT_KEY_BYTES = 32
KEY_ID_TEXT = b"pvebakery fingerprint key"
# secret_drift's reasons, in the order the summaries say them, and their words
DRIFT_WORDS = (("changed", "changed"), ("added", "added"), ("removed", "removed"),
               ("unrecorded", "not recorded before"), ("rekeyed", "recorded with another fingerprint key"))


def fingerprint_key(make=True):
    """FINGERPRINT_KEY's 32 bytes; made on first use when <make> (32 random bytes, 0600, O_EXCL, so two runs can't
    make two keys). None when it can't be read or made (the cluster filesystem read-only without quorum, or a file
    that isn't 32 bytes): then nothing is fingerprinted."""
    try:
        with open(FINGERPRINT_KEY, "rb") as f:
            key = f.read(FINGERPRINT_KEY_BYTES + 1)
    except FileNotFoundError:
        return _make_key() if make else None
    except OSError:
        return None
    return key if len(key) == FINGERPRINT_KEY_BYTES else None


def _make_key():
    key = os.urandom(FINGERPRINT_KEY_BYTES)
    try:
        os.makedirs(os.path.dirname(FINGERPRINT_KEY), mode=0o700, exist_ok=True)
        fd = os.open(FINGERPRINT_KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:   # another run made it first: that one's
        return fingerprint_key(make=False)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key)
    except OSError:   # half-written: gone again, so the next run makes it whole
        try:
            os.unlink(FINGERPRINT_KEY)
        except OSError:
            pass
        return None
    return key


def key_id(key):
    return hmac.new(key, KEY_ID_TEXT, hashlib.sha256).hexdigest()[:16]


def fingerprint(key, template, name, value):
    return hmac.new(key, f"{template}\0{name}\0{value}".encode(), hashlib.sha256).hexdigest()


def secret_record(lt, values, log):
    """{"secrets": {name: fingerprint}, "secrets_key": key id} for <lt>'s guest given <values> ({name: value}), to go
    into its guests.json row with `active` and `image`; {} for a template with no secrets, or when the key can't be
    read or made (no quorum: the next refresh records it). Never raises: it runs once the guest has passed its
    checks."""
    if not values:
        return {}
    try:
        key = fingerprint_key()
        if key is None:
            log.line(f"{lt['name']}: secret fingerprints not recorded (the key can't be read or made); the next "
                     "refresh records them")
            return {}
        return {"secrets": {n: fingerprint(key, lt["name"], n, v) for n, v in sorted(values.items())},
                "secrets_key": key_id(key)}
    except Exception as e:   # its type only, never its text
        log.line(f"{lt['name']}: secret fingerprints not recorded ({type(e).__name__}); the next refresh records them")
        return {}


def secret_drift(lt, cur, values, key):
    """[(name, why)] for <lt>'s secrets read now (<values>) against its guests.json row <cur>, sorted by name. why:
    changed, added (not in the record), removed (recorded, no longer in the template), unrecorded (the row has no
    record) or rekeyed (recorded with another key, or the key can't be read now). [] when nothing differs, and for a
    template with no secrets whose row records none."""
    rec = cur.get("secrets")
    rec = rec if isinstance(rec, dict) else None
    removed = [(n, "removed") for n in sorted(rec or ()) if n not in values]
    if rec is None:
        return [(n, "unrecorded") for n in sorted(values)]
    if key is None or cur.get("secrets_key") != key_id(key):
        return sorted([(n, "rekeyed") for n in values] + removed)
    out = [(n, "added" if n not in rec else "changed") for n in sorted(values)
           if not hmac.compare_digest(str(rec.get(n, "")).encode(),
                                      fingerprint(key, lt["name"], n, values[n]).encode())]
    return sorted(out + removed)


def secret_drift_text(drift):
    """secret_drift's [(name, why)] as the summaries say it: "secret db-password changed, secrets a, b removed"."""
    by = {}
    for n, why in drift:
        by.setdefault(why, []).append(n)
    return ", ".join(f"{'secrets' if len(by[why]) > 1 else 'secret'} {', '.join(by[why])} {words}"
                     for why, words in DRIFT_WORDS if by.get(why))


def baseline_record(lt, cur, values, log):
    """The scheduled check's rule for a row with no record, or one made with another key (decision 2): the record to
    write ({"secrets", "secrets_key"}, as secret_record), with no swap and no warning; None when the row's record
    was made with the current key (secret_drift then decides) or there's nothing to record. A baseline can't prove
    the guest has these values, so its caller posts one notice listing the guests baselined (baseline_text)."""
    if not values:
        return None
    key = fingerprint_key()
    if key is not None and isinstance(cur.get("secrets"), dict) and cur.get("secrets_key") == key_id(key):
        return None
    return secret_record(lt, values, log) or None


def baseline_text(names):
    return (f"fingerprints recorded for {', '.join(sorted(names))}: refresh them by name to be sure they match")


def secrets_status(tree, name=None, recorded=False, out=print, err=None, log=None):
    """pvebakery secrets status [<name>] [--recorded]: one line per guest and secret (guest, secret, source, ref,
    state), for each launch template with secrets or a guest whose row records some. State: current or changed (the
    value read now against the record), removed (recorded, no longer in the template: the guest still has it), or
    unknown (no guest, no record, another key, or not read now: the reason in brackets). With <recorded>, nothing is
    read: recorded, or unknown as above. Never a value or a fingerprint; a secret not read says only that (its
    reason goes to the journal, as a refresh's does). The key is never made here. A disabled template is listed too
    (`unknown (no guest)` if it has none). Returns the exit status: 0, 1 when guests.json can't be read, or 2 for a
    <name> that isn't a launch template."""
    err = err or (lambda text: print(text, file=sys.stderr))
    lts = tree["launch-templates"]
    if name is not None and name not in lts:
        err(f"{config.LOG_PREFIX}: secrets status: {name} isn't a launch template")
        return 2
    log = log or secretsrc._JournalLog()
    try:
        state = common.load_json(guest.guests_path())
    except (OSError, ValueError) as e:
        err(f"{config.LOG_PREFIX}: secrets status: guests.json not read ({type(e).__name__})")
        return 1
    key = fingerprint_key(make=False)
    kid = key_id(key) if key is not None else None
    rows = []
    for n in sorted(lts) if name is None else [name]:
        lt = lts[n]
        cur = state.get(n) if isinstance(state.get(n), dict) else None
        rec = cur.get("secrets") if cur and isinstance(cur.get("secrets"), dict) else None
        entries = [schema.secret_source(s) for s in lt.get("secrets") or []]
        if not entries and not rec:
            continue
        why = ("no guest" if not cur else "no record" if rec is None else "no key" if kid is None
               else "another key" if cur.get("secrets_key") != kid else None)
        listed = set()
        for s, e in zip(lt.get("secrets") or [], entries):
            if e is None:
                continue
            sname = e[-1]
            listed.add(sname)
            source, ref = ("secrets.dir", e[1]) if e[0] == "file" else (e[1], e[2])
            if recorded:
                state_word = (f"unknown ({why})" if why else "recorded" if sname in rec
                              else "unknown (not recorded)")
            elif why:
                state_word = f"unknown ({why})"
            elif sname not in rec:
                state_word = "unknown (not recorded)"
            else:
                try:
                    value = secretsrc.read_secrets(dict(lt, secrets=[s]), log)[sname]
                except instance.BuildFailed as x:
                    if x.stage == "stopped":
                        raise
                    log.line(f"secrets status: {x.detail}")
                    state_word = "unknown (not read)"
                else:
                    same = hmac.compare_digest(str(rec[sname]).encode(),
                                               fingerprint(key, lt["name"], sname, value).encode())
                    del value
                    state_word = "current" if same else "changed"
            rows.append((n, sname, source, ref, state_word))
        for sname in sorted(set(rec or ()) - listed):
            rows.append((n, sname, "-", "-", "removed"))
    if not rows:
        out("no guest has secrets")
        return 0
    head = ("guest", "secret", "source", "ref", "state")
    widths = [max(len(str(r[i])) for r in rows + [head]) for i in range(4)]
    for r in [head] + rows:
        out("  ".join(str(c).ljust(w) for c, w in zip(r, widths)) + "  " + r[4])
    return 0
