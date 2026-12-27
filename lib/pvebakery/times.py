"""pvebakery.times: every time the pipeline writes, prints or posts is UTC with a Z (stamp, read_time).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import datetime


# ---- times -----------------------------------------------------------------------------------------------
# Every time the pipeline writes (state.json, backoff.json, holds.json, idle.json, guests.json, daily.json's sources,
# parents.json, the manifests, metrics.jsonl) or prints, logs or posts is UTC with a Z: "2026-11-25T22:13Z", or
# "22:13:05Z" / "22:13Z" for a short stamp, always through stamp(). A stored time without a zone is read as the node's
# local time (read_time). Two things are local on purpose: a launch template's refreshWindow (the site config's
# timezone, else the node's local time: in_window) and the day in daily.json's "alerted" (the same zone's calendar day,
# a dedupe key that is never shown: warn_once). Comparisons are between aware UTC datetimes.
UTC = datetime.timezone.utc
MINUTE = "%Y-%m-%dT%H:%M"
OLDEST = datetime.datetime.min.replace(tzinfo=UTC)


def utc_now():
    return datetime.datetime.now(UTC)


def as_utc(t):
    """<t> as an aware UTC datetime. A naive one is the node's local time (Python's rule for astimezone)."""
    return t.astimezone(UTC)


def stamp(t, fmt=MINUTE):
    """<t> in UTC with a Z: "YYYY-MM-DDTHH:MMZ", or with fmt "%H:%M:%S" or "%H:%M" a short stamp. The one way the
    pipeline writes or shows a time."""
    return as_utc(t).strftime(fmt) + "Z"


def parse_time(v):
    """A stored time as written, aware ("…Z", "…+00:00") or naive. Raises TypeError or ValueError."""
    if not isinstance(v, str):
        raise TypeError(f"not a time: {v!r}")
    return datetime.datetime.fromisoformat(v[:-1] + "+00:00" if v.endswith("Z") else v)


def read_time(v):
    """A time the pipeline stored, as an aware UTC datetime; raises TypeError or ValueError if it isn't one. "…Z" is
    UTC. A value without a zone is read as the node's local time (as_utc), so naive and UTC values compare as
    instants. A naive value is off by the difference only if the node's time zone changed between the write and the
    read. The next write of each value is UTC."""
    try:
        return as_utc(parse_time(v))
    except OverflowError:   # a naive value at the datetime limits, shifted past them: not a time, as a bad string
        raise ValueError(f"not a time: {v!r}") from None


def shown_time(v):
    """A stored time for a line, a post or the dry run: UTC with a Z (a naive one converted, read_time); anything
    that isn't a time as it is, so a line is never lost to a bad value."""
    try:
        return stamp(read_time(v))
    except (TypeError, ValueError):
        return str(v)


def time_key(v):
    """read_time() for sorting newest first: a missing or unreadable value sorts as the oldest."""
    try:
        return read_time(v)
    except (TypeError, ValueError):
        return OLDEST
