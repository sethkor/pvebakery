"""pvebakery.schedule: the timers' runs: daily (sources, due builds, warnings,
refreshes) and the weekly summary.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import copy
import datetime
import os
import subprocess
import sys

from pvebakery import (cluster, common, config, distribution, dryrun, guest, integrity, jobs, nodeinstall, parentdefs,
                       pipeline, pve, releases, times, waiting)


# ---- schedules, alerts and the weekly summary ----------------------------------------------------------------
# Image Builder's "run only when dependency updates are available", on a timer: every day (DAILY_RUNS, in
# pvebakery.yaml's `timezone`, else the node's local time, as systemd's OnCalendar) the runner resolves the dependency
# sources, starts the pipelines that are due and refreshes guests (a guest with a refreshWindow only in it, so the 03:00
# run's refresh). It warns when a source has been unreachable for 2 days, a parent's signed checksum file doesn't verify
# (at once) or an image is older than 35, at most once a day each, and posts a summary to routine notifications every
# Monday.

SYSTEMCTL = config.env("SYSTEMCTL", "systemctl")
SYSTEMD_RUN = config.env("SYSTEMD_RUN", "systemd-run")
SOURCE_DOWN_DAYS = config.CFG["warn.source_down_days"]
IMAGE_MAX_DAYS = config.CFG["warn.image_max_days"]
DAILY_RUNS = ("02:15", "03:00")   # the daily timer's (units.render): the second a second chance for the first
DAILY_DELAY = 5   # minutes at most after each: the timer's RandomizedDelaySec, so nodes don't ask upstream at once
DAILY_REACH = 2 * DAILY_DELAY   # minutes after each by which its refresh has started, a slow source check included


def down_long_enough(last, now):
    """True when <last> (a stored time, read_time; None: never reached) is SOURCE_DOWN_DAYS before <now>, less an hour:
    the timer's RandomizedDelaySec (5 min) and its two runs (02:15, 03:00) put the same run two days on at 47 h 11 min
    or so, and a timedelta's whole .days would make that warning a day late."""
    if not last:
        return True
    return times.as_utc(now) - times.read_time(last) >= datetime.timedelta(days=SOURCE_DOWN_DAYS, hours=-1)


def daily_path():
    return os.path.join(config.CLUSTER_LIB, "daily.json")


def in_window(window, now):
    """refreshWindow "HH:MM-HH:MM" in pvebakery.yaml's `timezone`, else the node's local time, not UTC like every
    other time here: a quiet hour is a time of day where the people are. One that wraps past midnight works too."""
    # <now> (UTC, or naive: already local) in TZ (default: the node's local time)
    return window_has(window, now.astimezone(config.TZ).time())


def window_has(window, t):
    """Whether <t>, a time of day in the window's own zone, is in refreshWindow <window>."""
    a, b = (datetime.datetime.strptime(x, "%H:%M").time() for x in window.split("-"))
    return a <= t < b if a < b else (t >= a or t < b)


def window_warnings(tree):
    """`check`'s warnings for the loaded tree: each enabled launch template whose refreshWindow no scheduled run starts
    in (DAILY_RUNS, up to DAILY_REACH minutes late), so every one skips the guest. Never a failure: a run still going
    when the window opens refreshes it (launch.refresh_all), and a site may have a timer of its own."""
    starts = [(datetime.datetime.strptime(r, "%H:%M") + datetime.timedelta(minutes=m)).time()
              for r in DAILY_RUNS for m in range(DAILY_REACH + 1)]
    zone = config.CFG["timezone"] or "the node's local time"
    return [f"launch-templates/{name}.yml: refreshWindow {lt['refreshWindow']}: no scheduled run starts in it (they're "
            f"at {' and '.join(DAILY_RUNS)}, {zone}): the guest is refreshed only by name, or by a run still going "
            "when it opens"
            for name, lt in sorted(tree["launch-templates"].items())
            if lt["enabled"] and lt.get("refreshWindow")
            and not any(window_has(lt["refreshWindow"], t) for t in starts)]


def daily_warn(name, key, now, text, log):
    """warn_once through daily.json, never a ❌ and never an exception: daily.json unreadable, it posts (and may
    again); not writable (/etc/pve read-only without quorum), the ⚠️ may repeat."""
    try:
        rec = common.load_json(daily_path())
    except (OSError, ValueError) as e:
        log.line(f"{name}: daily.json unreadable ({type(e).__name__}); the warning may post again")
        rec = {}
    before = copy.deepcopy(rec)
    if not warn_once(rec, key, now, text):   # posted already today: nothing to record (a drift checks every run)
        return
    try:
        cluster.update_json(daily_path(), before, rec)
    except OSError as e:
        log.line(f"{name}: the warning's record not written ({type(e).__name__}); it may post again")


def warn_once(rec, key, now, text):
    """Post <text> to alerts (common.slack: the journal has it too) once per calendar day for <key>; True if it posted
    (<rec> changed). The day is a local one (config.TZ): a dedupe key, never shown."""
    day = now.astimezone(config.TZ).strftime("%Y-%m-%d")
    if rec.setdefault("alerted", {}).get(key) == day:
        return False
    rec["alerted"][key] = day
    common.slack(text, alert=True)
    return True


def daily(tree, now, state_path=None):
    """The daily run: sources, due builds (started in the background), stale-image, unreachable- and
    unverified-source warnings, then the guests' refresh (in the background; distribution is the caller's and each
    build's). A unit that doesn't start holds none of the others up: raises RuntimeError naming it, once they're all
    asked for.
    Returns the names of the pipelines it started."""
    # Release skew first (up to 30 s a hung node): every other node's pvebakery release, for the summary; recorded,
    # never a failure or an alert.
    try:
        skew = releases.check(now)
    except Exception as e:   # check doesn't raise; if it did, skew mustn't stop the builds
        skew = {"at": times.stamp(now), "release": nodeinstall.release(), "error": type(e).__name__}
    try:
        rec = common.load_json(daily_path())
    except ValueError as e:   # warnings' dedupe and dates only: a warning may post again, and no build waits for it
        print(f"{config.LOG_PREFIX}: {daily_path()} unreadable ({type(e).__name__}): taken as empty, written afresh",
              file=sys.stderr)
        rec = {}
    before = copy.deepcopy(rec)
    rec["releases"] = skew
    state = pipeline.load_state(state_path or config.STATE)
    enabled = {n: p for n, p in tree["pipelines"].items() if p["enabled"]}
    wanted = sorted({s for p in enabled.values()
                     for s in dryrun.recipe_sources(tree["recipes"][p["recipe"].split("/")[0]][p["recipe"].split("/")[1]])})
    sources = dryrun.resolve_all(wanted)
    seen = rec.setdefault("sources", {})
    for s, cur in sources.items():
        if "version" in cur:
            seen[s] = times.stamp(now)
            for k in (f"source:{s}", f"unverified:{s}"):
                rec.get("alerted", {}).pop(k, None)
            continue
        last = seen.get(s)
        if cur.get("unverified"):   # a signature that doesn't check out may be tampering: no grace, its own key
            warn_once(rec, f"unverified:{s}", now, f":warning: image pipeline: {s} unverified: its checksum file "
                      f"doesn't verify by the pinned key ({cur.get('error')}); no build takes it, and images keep "
                      f"their current age until it verifies. The cause may be this node's (sqv missing or timing "
                      f"out, a bad shipped keyring: the error says which) or the upstream's: check both before "
                      f"trusting its next build")
        elif down_long_enough(last, now):
            warn_once(rec, f"source:{s}", now, f":warning: image pipeline: {s} unreachable "
                      f"{'since ' + times.shown_time(last) if last else 'and never reached'} ({cur.get('error')}); images "
                      f"keep their current age until it's back")
    # The security indexes the enabled pipelines' parents take fixes from: the only trigger that gets a fix into a VM
    # before its 30-day rebuild (VMs take no updates in place), so none may stop silently. Each is recorded and
    # alerted under its own name. Unreachable warns like a source (after SOURCE_DOWN_DAYS); one that answers with
    # something this code can't read (a moved URL, a format change) warns the same day.
    indexes = {}
    for s in integrity.security_names(tree, enabled):
        indexes[s], err = integrity.try_security_index(s)
        if err is None:
            seen[s] = times.stamp(now)
            rec.get("alerted", {}).pop(f"source:{s}", None)
            continue
        last = seen.get(s)
        if not integrity.transient(err) or down_long_enough(last, now):
            warn_once(rec, f"source:{s}", now, f":warning: image pipeline: {parentdefs.SECURITY[s].title} "
                      f"{'unreachable' if integrity.transient(err) else 'unreadable'} "
                      f"{'since ' + times.shown_time(last) if last else 'and never read'} ({type(err).__name__}: {err}); "
                      f"no image built from its parents is rebuilt for a security fix until it's back")
    for rn, ms in distribution.newest_manifests(tree).items():
        if not ms or not any(p["recipe"].split("/")[0] == rn for p in enabled.values()):
            continue
        age = (times.as_utc(now) - times.read_time(ms[0]["created"])).days
        if age > IMAGE_MAX_DAYS:
            warn_once(rec, f"age:{rn}", now, f":warning: image {ms[0]['image']} is {age} days old (the monthly "
                      f"build didn't happen): pvebakery run --dry-run says why")
    for line in releases.summary_lines(rec["releases"], nodeinstall.release()):   # the journal's copy
        print(f"{config.LOG_PREFIX}: {line[2:]}", file=sys.stderr)
    # Only what this run changed: a build or a refresh that ran beside it writes its own warnings there too.
    cluster.update_json(daily_path(), before, rec)
    started, not_started = [], []

    def start(unit):
        try:
            pve.run([SYSTEMCTL, "start", "--no-block", unit])
            return True
        except (OSError, subprocess.SubprocessError) as e:   # systemd shutting down refuses it, say
            why = common.tail(getattr(e, "stderr", None) or str(e), 1)
            print(f"{config.LOG_PREFIX}: {unit} not started: {why}", file=sys.stderr)
            not_started.append(f"{unit} ({why})")
            return False
    security = integrity.pending_security(tree, indexes, state)
    decisions = dryrun.plan(tree, state, sources, now, sorted(enabled), security)
    again = start_line({name: decision for name, decision, _ in decisions})
    for name, decision, reasons in decisions:
        if decision == "build":
            if f"build {name}" not in again and not start(f"{config.UNIT_PREFIX}@{name}.service"):
                continue
            started.append(name)
            print(f"{config.LOG_PREFIX}: {name} started: {'; '.join(reasons)}")
    # Always: a build refreshes only its own recipe's guests, so the others (a guest due in its window) need this
    # run too. It runs beside the builds just started.
    if "refresh" not in again:
        start(f"{config.UNIT_PREFIX}-refresh.service")
    if not_started:
        raise RuntimeError(f"not started: {', '.join(not_started)}; whatever else was due is")
    return started


def start_line(decisions):
    """The daily run's look at the jobs waiting for a lock (waiting.py): a build no longer due (up to date, or its
    pipeline disabled or gone; <decisions>: {enabled pipeline: plan()'s decision}) leaves the line, and one nothing
    waits as (its node restarted, or another node was the runner) is started again, before the builds newly due. One
    whose source is down keeps its place. One that is "failed" or "backing off" is started: every run of a job takes
    it out of the line, so it was asked for by hand since, as `pvebakery run` retries. Returns the jobs started; best
    effort, as the due builds start anyway."""
    try:
        line = waiting.queue_read()
        builds = {k: decisions.get(k.partition(" ")[2]) for k in line
                  if k.startswith("build ") and line[k].get("restart")}
        # (with no pipeline enabled, plan() reads the empty list as all of them: each "disabled (would: …)")
        gone = [k for k, d in builds.items() if (d in (None, "up to date") or d.startswith("disabled"))
                and not waiting.queue_live(line[k])]
        if gone:
            waiting.queue_drop(*gone)
            print(f"{config.LOG_PREFIX}: no longer due, so not waiting for the lock: {', '.join(gone)}")
    except OSError as e:
        print(f"{config.LOG_PREFIX}: {waiting.queue_path()}: {e}; the jobs in it are left", file=sys.stderr)
        return []
    return jobs.start_waiting([k for k in line if k not in gone and builds.get(k) != "waiting"])


def summary(tree, now):
    """Monday's summary (a routine notification): every pipeline's newest image, its age, the versions it resolved
    (other than its parent) and CVE counts, every guest's image and last refresh, and each node not on the runner's
    pvebakery release (release skew, from the daily run's record)."""
    lines = []
    manifests = distribution.newest_manifests(tree)
    for name, p in sorted(tree["pipelines"].items()):
        rn = p["recipe"].split("/")[0]
        ms = manifests.get(rn) or []
        if not ms:
            lines.append(f"• {name}: no image yet" + ("" if p["enabled"] else " (disabled)"))
            continue
        m = ms[0]
        age = (times.as_utc(now) - times.read_time(m["created"])).days
        cves = integrity.cve_text(m.get("cves"))
        res = "".join(f", {s} {v}" for s, v in sorted((m.get("resolved") or {}).items()) if s not in config.PARENTS)
        unstored = "" if distribution.is_published(m) else " (not published)"
        lines.append(f"• {name}: {m['image']}{unstored}, {age} d old, {cves}{res}")
    guests = common.load_json(guest.guests_path())
    for g, lt in sorted(tree["launch-templates"].items()):
        cur = guests.get(g) or {}
        if cur and lt["refresh"] == "warm-pool":
            lines.append(f"• guest {g}: workers {' '.join(sorted(cur.get('workers') or {})) or 'none'} on "
                         f"{cur.get('image')} for VM {cur.get('dispatcher')}, refreshed {times.shown_time(cur.get('at'))}")
            continue
        if cur and lt["refresh"] == "template":
            for node, n in sorted((cur.get("nodes") or {}).items()):
                prev = n.get("previous") or {}
                lines.append(f"• template {g} on {node}: VM {n.get('active')} from {n.get('image')}, "
                             f"made {times.shown_time(n.get('at'))}"
                             + (f"; VM {prev['vmid']} waits for its last linked clone" if prev.get("vmid") else ""))
            continue
        lines.append(f"• guest {g}: " + (f"VM {cur.get('active')} on {cur.get('image')}, "
                                         f"refreshed {times.shown_time(cur.get('at'))}" if set(cur) - {"half_made"}
                                         else "not created")
                     + ("" if lt["enabled"] else " (disabled)"))
    try:   # the daily run's record of every node's release (releases.check)
        skew = common.load_json(daily_path()).get("releases")
    except (OSError, ValueError) as e:
        lines.append(f"• pvebakery releases: daily.json unreadable ({type(e).__name__})")
    else:
        lines += releases.summary_lines(skew, nodeinstall.release())
    lines += [f"• {job}: {since}" for job, since in [*jobs.running().items(), *waiting.queue_since().items()]]
    text = ":calendar: image pipeline, weekly\n" + "\n".join(lines)
    common.slack(text, alert=False)
    return text
