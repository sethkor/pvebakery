"""pvebakery.units: the systemd units pvebakery runs as, written for this site (`pvebakery units DIR`; install.sh).

The daily run starts <unit_prefix>@<pipeline>.service for each due build and <unit_prefix>-refresh.service for the
guests (schedule.py), and a job that frees its lock restarts the units of those that gave up waiting for it
(waiting.py), so their names come from the site config's naming.unit_prefix, and every ExecStart runs the entry
this copy was started as (bin/pvebakery, through its realpath: the install's `current` symlink resolves to one release),
with Environment=PVEBAKERY_CONFIG naming the site config the names came from. A unit file of that name that pvebakery
didn't write (no HEADER) is never overwritten. Two timers: the daily run, twice (02:15 and 03:00: the same command,
either of which may start builds and the refresh; the second is a second chance when the first couldn't run, a source
down or a job still holding the lock; each node runs it, and every node but the runner exits quietly), and the weekly
summary (Monday 09:00), both in the site config's `timezone`, as refreshWindow is (null: the node's own). Timeouts:
job_start_min() and jobs.STOP_LIMIT for builds and refreshes (below); the daily run 30 minutes and the summary 5, each
alerting if systemd stops it (cli). Builds and refreshes run at nice 10 with idle I/O, so the node's guests come
first.
"""
import os
import sys

from pvebakery import config, jobs, schedule

# Build and refresh units: a start limit of a job's own maximum (jobs.JOB_MAX, the site's jobs.max_minutes) plus the
# wait for its lock, and for a build the wait for room beside another (with jobs.max_builds over 1), for the library and
# an hour (jobs.PUBLISH_TIME) to copy its image and refresh its guests after the longest such wait, so systemd stops
# only a run that hung or ran past what the cluster allows; a component step may set a longer timeoutSeconds, and a
# build that long is stopped here and alerts. A stop limit of the worst-case put-back (jobs.STOP_LIMIT, from
# instance.PUT_BACK_WORST), rounded up, so systemd never kills one half done. KillMode=mixed: a stop's SIGTERM goes to
# pvebakery alone, never to the ssh, pvesh and qm calls a put-back or a build's or failed refresh's cleanup is making
# (recovery.stop_deferred keeps the stop until it's done), nor to a same-identity VM swap's import, which it waits for
# too (launch.import_root); anywhere else pvebakery itself kills the command a stop cuts
# short, but not what that command had started on this node (an extract's tar), which runs on until systemd SIGKILLs
# whatever is left once pvebakery has exited: a cleanup that meets it (a volume still busy) leaves the volume to the
# next run. A run record counts as held through both (jobs.job_stale_after). A new guest's create is waited for too,
# and never cut short (instance.create_guest).
def job_start_min(build):
    """The TimeoutStartSec of the <build> units, or else of the refresh unit, in minutes: jobs.job_limit, rounded up."""
    return -(-jobs.job_limit(build) // 60)


AFTER = "After=network-online.target pve-cluster.service pve-guests.service\nWants=network-online.target\n"


def entry():
    """The command every unit runs: this copy's bin/pvebakery, as installed (not through a symlink in sbin)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin",
                        "pvebakery")


HEADER = "# Written by `pvebakery units`"   # a unit file without it is someone else's: never overwritten


def render(prefix=None, bin_path=None, config_file=False):
    """{file name: content} of every unit, for naming.unit_prefix <prefix> and the entry <bin_path>. Each service runs
    with the site config the names came from (<config_file>, default the one this run read: --config,
    $PVEBAKERY_CONFIG or a default path), so the units and their names never come from different files. The path the
    search finds (config.is_default) gets no Environment line: the service searches as this run did, so moving the
    config from /etc/pvebakery to /etc/pve needs no new units."""
    p, exe = prefix or config.UNIT_PREFIX, bin_path or entry()
    if any(c.isspace() or c in '%$"\'\\' for c in exe):   # ExecStart splits on spaces, expands % and $
        raise ValueError(f"{exe!r}: pvebakery's path has a space, %, quote or backslash; install it elsewhere")
    conf = config.CONFIG_FILE if config_file is False else config_file
    env = ("" if not conf or config.is_default(conf)
           else f'Environment="PVEBAKERY_CONFIG={systemd_value(os.path.abspath(conf))}"\n')
    head = f"{HEADER} (pvebakery {_version()}): run it again rather than editing this file.\n"

    def service(desc, args, start, stop=None, heavy=False, after=AFTER):
        return (f"{head}[Unit]\nDescription=pvebakery: {desc}\n{after}\n[Service]\nType=oneshot\n{env}"
                f"ExecStart=/usr/bin/python3 -I {exe} {args}\nTimeoutStartSec={start}\n"
                + (f"KillMode=mixed\nTimeoutStopSec={stop}\n" if stop else "")
                + ("Nice=10\nIOSchedulingClass=idle\n" if heavy else ""))

    zone = f" {config.CFG['timezone']}" if config.CFG["timezone"] else ""   # a zone systemd reads too (tzdata's)

    def timer(desc, *when, extra=""):
        return (f"{head}[Unit]\nDescription=pvebakery: {desc}\n\n[Timer]\n"
                + "".join(f"OnCalendar={w}{zone}\n" for w in when) + extra
                + "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
    build, refresh = (f"{job_start_min(b)}min" for b in (True, False))
    return {
        f"{p}@.service": service("image pipeline %i", "run %i", build, f"{jobs.STOP_LIMIT // 60}min", heavy=True),
        f"{p}-refresh.service": service("refresh guests from launch templates", "refresh", refresh,
                                        f"{jobs.STOP_LIMIT // 60}min", heavy=True),
        f"{p}-daily.service": service("daily dependency check, builds and refreshes", "daily", "30min",
                                      after="After=network-online.target pve-cluster.service\n"
                                            "Wants=network-online.target\n"),
        f"{p}-daily.timer": timer("daily dependency check, builds and refreshes",
                                  *(f"*-*-* {t}" for t in schedule.DAILY_RUNS),
                                  extra=f"RandomizedDelaySec={schedule.DAILY_DELAY}min\n"),
        f"{p}-summary.service": service("weekly summary", "summary", "5min",   # it reads the cluster's state too
                                        after="After=network-online.target pve-cluster.service\n"
                                              "Wants=network-online.target\n"),
        f"{p}-summary.timer": timer("weekly summary", "Mon *-*-* 09:00"),
    }


def systemd_value(path):
    """<path> as a double-quoted systemd value: % doubled (a specifier otherwise). A path with a quote, a backslash or
    a control character is refused (ValueError): it can't be written so systemd reads the same path back."""
    if any(c in path for c in '"\\') or any(ord(c) < 32 for c in path):
        raise ValueError(f"{path!r}: a site config path with a quote, backslash or control character")
    return path.replace("%", "%%")


def _version():
    """The VERSION file beside lib/, or "unknown"."""
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(entry())), "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def write(directory):
    """Every unit into <directory> (each written beside itself, then renamed over the old one); prints each name.
    Returns 0, or 1 if one couldn't be written or a file of that name is someone else's (no HEADER): a site's own
    unit is never overwritten, and nothing is written then."""
    try:
        units = render()
    except ValueError as e:
        print(f"{config.LOG_PREFIX}: units not written: {e}", file=sys.stderr)
        return 1
    theirs = []
    for name in units:
        try:
            with open(os.path.join(directory, name), encoding="utf-8", errors="replace") as f:
                if not f.read(len(HEADER)).startswith(HEADER):
                    theirs.append(name)
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"{config.LOG_PREFIX}: {name} in {directory} unreadable ({type(e).__name__})", file=sys.stderr)
            return 1
    if theirs:
        print(f"{config.LOG_PREFIX}: {', '.join(theirs)} in {directory} weren't written by pvebakery units: nothing "
              "written. Move them aside (or set naming.unit_prefix to another name) and run it again", file=sys.stderr)
        return 1
    paths = [os.path.join(directory, name) for name in units]
    try:   # every file written first, then all renamed: a write that fails leaves the old units as they were
        os.makedirs(directory, exist_ok=True)
        for path, text in zip(paths, units.values()):
            with open(path + ".new", "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(path + ".new", 0o644)
        for path in paths:
            os.replace(path + ".new", path)
            print(path)
    except OSError as e:
        for path in paths:
            try:
                os.remove(path + ".new")
            except OSError:
                pass
        print(f"{config.LOG_PREFIX}: units not written to {directory}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0
