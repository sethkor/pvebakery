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

rotation_check() is the scheduled run's check of an up-to-date guest (secretRotation: auto swaps it onto the same
image, notify warns once a day, manual never checks), at most once per SECRETS_CHECK_GAP. A rotation that failed its
checks records the digest of the values it tried in the guest's holds.json entry (set_rotation_hold), so the same
values aren't tried again on the same image.

A name used from another of pvebakery's modules is read as that module's attribute at each call, which is where tests
patch it (FINGERPRINT_KEY here).

secrets_status() is `pvebakery secrets status`: each guest's secrets and whether it has the current value, never a
value or a fingerprint.
"""
import datetime
import hashlib
import hmac
import os
import sys
import time

from pvebakery import common, config, guest, instance, launch, schedule, schema, secretsrc, times

FINGERPRINT_KEY = config.env("FINGERPRINT_KEY",
                             os.path.join(config.CFG["state.records"], "sources", ".fingerprint-key"))
FINGERPRINT_KEY_BYTES = 32
# The gap between two of a guest's scheduled secret checks (rotation_check)
SECRETS_CHECK_GAP = datetime.timedelta(hours=20)
KEY_REMAKE_AFTER = 60   # seconds: a short key file younger than this may be another run's, still being written
KEY_ID_TEXT = b"pvebakery fingerprint key"
# secret_drift's reasons, in the order the summaries say them, and their words
DRIFT_WORDS = (("changed", "changed"), ("added", "added"), ("removed", "removed"),
               ("unrecorded", "not recorded before"), ("rekeyed", "recorded with another fingerprint key"))


def fingerprint_key(make=True):
    """FINGERPRINT_KEY's 32 bytes; made on first use when <make> (32 random bytes, 0600, O_EXCL, so two runs can't
    make two keys). A file shorter than 32 bytes and over KEY_REMAKE_AFTER old (a run killed between _make_key's create
    and its write) is made again when <make>: no record can have used it. Two runs that both read the short file
    could race there, one unlinking the key the other has just made and used; the library lock serialises them, so
    it's left at that (the loser's records are re-baselined, one notice, no swap). None when it can't be read or made
    (the cluster filesystem read-only without quorum, or a file of another size: fingerprint_key_problem says which),
    and then nothing is fingerprinted."""
    try:
        with open(FINGERPRINT_KEY, "rb") as f:
            key = f.read(FINGERPRINT_KEY_BYTES + 1)
            age = time.time() - os.fstat(f.fileno()).st_mtime
    except FileNotFoundError:
        return _make_key() if make else None
    except OSError:
        return None
    if len(key) == FINGERPRINT_KEY_BYTES:
        return key
    if make and len(key) < FINGERPRINT_KEY_BYTES and age > KEY_REMAKE_AFTER:   # a fresh one may still be being written
        try:
            os.unlink(FINGERPRINT_KEY)
        except FileNotFoundError:   # another run removed it first: its make or ours wins (O_EXCL)
            pass
        except OSError:
            return None
        return _make_key()
    return None


def fingerprint_key_problem():
    """Why fingerprint_key() is None, for a log line or `secrets status`: "no key", "unreadable key" (a file of
    another size, or one that can't be read: its fix is said too), or None when it isn't."""
    try:
        size = os.stat(FINGERPRINT_KEY).st_size
    except FileNotFoundError:
        return "no key"
    except OSError:
        return "unreadable key"
    if size == FINGERPRINT_KEY_BYTES:
        return None if fingerprint_key(make=False) is not None else "unreadable key"
    if size < FINGERPRINT_KEY_BYTES:   # half-written: fingerprint_key makes it again once it's a minute old
        return "unreadable key (too short: the next refresh over a minute from its write makes it again)"
    return (f"unreadable key (too long: delete {FINGERPRINT_KEY} and the next refresh makes a new one, which "
            "baselines every guest's fingerprints again)")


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
            why = fingerprint_key_problem() or ""
            log.line(f"{lt['name']}: secret fingerprints not recorded" + (
                f": {why}" if why.startswith("unreadable key (") else " (the key can't be read or made); the next "
                "refresh records them"))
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


def rotation_mode(lt):
    """<lt>'s secretRotation: as set, else auto for two-slots (cattle: a new slot, no downtime) and notify for
    same-identity (pets: a swap with downtime, so rotated deliberately). A two-slots template with a dataVolume is
    notify too: its handover stops the guest for a minute or two while the volume moves."""
    if lt.get("secretRotation"):
        return lt["secretRotation"]
    return "auto" if lt["refresh"] == "two-slots" and not lt.get("dataVolume") else "notify"


def rotation_digest(fingerprints):
    """The digest of {name: fingerprint} a rotation tried, for its guest's holds.json entry: changed values change it.
    Made from keyed fingerprints, so it says nothing about a value."""
    return hashlib.sha256("\0".join(f"{n}\0{fingerprints[n]}" for n in sorted(fingerprints)).encode()).hexdigest()[:16]


def set_rotation_hold(name, digest, image, step, now, log):
    """A rotation that failed in one of HOLD_STEPS (the new slot or root failed its checks): its guest's holds.json
    entry becomes {rotation: <digest>, image, step, at}, so rotation_check doesn't try the same values again on the
    same image. No `template`, so held() never takes it for an image's hold. True if written."""
    try:
        try:
            holds = common.load_json(launch.holds_path())
        except ValueError:
            log.line(f"refresh {name}: holds.json unreadable; replaced")
            holds = {}
        holds[name] = {"rotation": digest, "image": image, "step": step, "at": times.stamp(now)}
        common.write_json(launch.holds_path(), holds)
        return True
    except (OSError, ValueError) as e:
        log.line(f"refresh {name}: the failed rotation not recorded ({type(e).__name__}); the next check tries again")
        return False


def rotation_held(name, digest, image):
    """<name>'s failed-rotation entry if it tried these values (<digest>) on <image>, else None (an unreadable
    holds.json holds nothing)."""
    try:
        h = common.load_json(launch.holds_path()).get(name)
    except (OSError, ValueError, AttributeError):
        return None
    return h if isinstance(h, dict) and h.get("rotation") == digest and h.get("image") == image else None


def rotation_check(name, lt, cur, state, now, log):
    """The scheduled run's check of an up-to-date guest's secrets (refresh, rotate): after the up-to-date pass's own
    work, at most once per SECRETS_CHECK_GAP (`secrets_checked` in its guests.json row, written once its secrets were
    read), never in a build's refreshes and never for secretRotation manual (no source called). A row with no
    record, or one made with another key, gets one (baseline_record): no swap and no warning, and the run posts one
    notice naming the guests baselined (log.baselined). Otherwise secret_drift decides: nothing differs, nothing
    happens; notify posts one ⚠️ a day; auto returns the drift for refresh to swap onto the same image (log.rotations
    records the digest of the values tried, for refresh_one). Values a rotation already failed with on this image
    (rotation_held) aren't tried again: one ⚠️ a day. Returns the drift to apply, or None. Never raises but for a
    stop: a secret that can't be read is a log line (and a ⚠️ a day for a guest's own, as a refresh's), and the next
    run tries again."""
    mode = rotation_mode(lt)
    if mode == "manual" or not (lt.get("secrets") or isinstance(cur.get("secrets"), dict)):
        return None
    try:
        last = times.read_time(cur["secrets_checked"]) if cur.get("secrets_checked") else None
    except (TypeError, ValueError):
        last = None
    if last is not None and times.as_utc(now) - last < SECRETS_CHECK_GAP:
        return None
    try:
        values = secretsrc.read_secrets(lt, log)
    except instance.BuildFailed as e:
        if e.stage == "stopped":
            raise
        log.line(f"{name}: up to date; secrets not read ({e.detail}): rotation not checked, the next run tries")
        if not getattr(e, "temporary", False):   # a source that's down: one ⚠️ for its guests (report_sources)
            schedule.daily_warn(name, f"secret:{name}", now, f":warning: guest {name}: its secrets weren't read for "
                                f"the rotation check: {e.detail}. Retried each run", log)
        return None
    except Exception as e:   # its type only: it handled a value
        log.line(f"{name}: up to date; secrets not read ({type(e).__name__}): rotation not checked, the next run "
                 "tries")
        return None
    try:
        key = fingerprint_key(make=bool(values))
        if values and key is None:   # no record could be written: it would swap or warn every day
            why = fingerprint_key_problem() or "the key can't be read or made"
            log.line(f"{name}: up to date; the secret fingerprint key: {why}: rotation not checked")
            schedule.daily_warn(name, "fingerprint-key", now, f":warning: secret rotation not checked: the "
                                f"fingerprint key: {why}", log)
            return None
        drift, digest = [], None
        base = baseline_record(lt, cur, values, log)
        if base:
            cur.update(base)
        else:
            drift = secret_drift(lt, cur, values, key)
            if drift:
                digest = rotation_digest({n: fingerprint(key, lt["name"], n, v) for n, v in values.items()})
        del values
    except Exception as e:   # its type only: it handled a value
        log.line(f"{name}: up to date; secret drift not checked ({type(e).__name__}); the next run tries")
        return None
    cur["secrets_checked"] = times.stamp(now)
    try:
        common.write_json(guest.guests_path(), state)
    except OSError as e:   # no quorum: checked again next run, and a baseline recorded then
        log.line(f"{name}: up to date; secrets_checked not recorded ({type(e).__name__}); the next run checks again")
        if base:
            return None
    if base:
        log.line(f"{name}: up to date; secret fingerprints recorded as a baseline (no record before, or another "
                 "key's): no swap")
        if getattr(log, "baselined", None) is None:
            log.baselined = []
        log.baselined.append(name)
        return None
    if not drift:
        log.line(f"{name}: up to date; secrets checked, none changed")
        return None
    try:
        return _act_on_drift(name, lt, cur, mode, drift, digest, now, log)
    except Exception as e:   # its type only, as above; secrets_checked is written, so the next check is a day on
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":
            raise
        log.line(f"{name}: up to date; secrets changed, but acting on it failed ({type(e).__name__}); the next check "
                 "(within a day) tries")
        schedule.daily_warn(name, f"rotation-error:{name}", now, f":warning: guest {name}: its secrets changed, but "
                            f"the rotation check failed acting on it ({type(e).__name__}); the next check (within a "
                            "day) tries", log)
        return None


def _act_on_drift(name, lt, cur, mode, drift, digest, now, log):
    """rotation_check's last step, for a guest whose secrets differ from its record: a ⚠️ for a held rotation or
    notify, or the drift to swap for auto."""
    text = secret_drift_text(drift)
    where = sorted({src for n, _ in drift for src in [secret_where(lt).get(n)] if src})
    h = rotation_held(name, digest, cur.get("image"))
    if h:
        log.line(f"{name}: up to date, but {text}: a rotation to these values failed at {h.get('step')} "
                 f"({times.shown_time(h.get('at'))}); not tried again")
        schedule.daily_warn(name, f"rotation-failed:{name}", now, f":warning: guest {name}: {text}"
                            + (f" in {', '.join(where)}" if where else "") + f", but its rotation failed at "
                            f"{h.get('step')} ({times.shown_time(h.get('at'))}) and isn't tried again with these "
                            f"values. Changed values, a new image or `{config.hint('refresh', name=name)}` try again",
                            log)
        return None
    if mode == "notify":
        log.line(f"{name}: up to date, but {text}: not applied (secretRotation notify)")
        schedule.daily_warn(name, f"rotation:{name}", now, f":warning: guest {name}: {text}"
                            + (f" in {', '.join(where)}" if where else "") + ", not applied: "
                            f"`{config.hint('refresh', name=name)}` applies it (a swap onto the same image)", log)
        return None
    log.line(f"{name}: up to date, but {text}: swapping onto the same image to apply them (secretRotation auto)")
    if getattr(log, "rotations", None) is None:
        log.rotations = {}
    log.rotations[name] = digest
    return drift


def secret_where(lt):
    """{name in the guest: where its value comes from}: a source's name, or secrets.dir for a file."""
    out = {}
    for s in lt.get("secrets") or []:
        e = schema.secret_source(s)
        if e is not None:
            out[e[-1]] = "secrets.dir" if e[0] == "file" else e[1]
    return out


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
        why = ("no guest" if not set(cur or ()) - {"half_made"} else "no record" if rec is None
               else (fingerprint_key_problem() or "unreadable key").split(" (")[0] if kid is None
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
