"""pvebakery.config: the site config (pvebakery.yaml) loaded at import, and every constant made from it: storage, state
and log paths, names and tags, the commands it runs, plus the tree's own limits (names, AWSTOE actions, sources' URLs).

A name another module uses is read as this module's attribute (config.CFG, config.STORAGE) at each call, which is
where tests patch it.
"""
import datetime
import fnmatch
import os
import re
import shlex
import string
import sys
import zoneinfo

import yaml

import pvebakery
from pvebakery import parentdefs

# ---- the site config: pvebakery.yaml ----------------------------------------------------------------------------
# What belongs to this cluster rather than to the pipeline: where the tree is, storage and state paths, names and
# tags, the zone refreshWindow is read in, and the ties to the rest of a site (which node runs the jobs, a command
# after a key is read back, the journal export before a disk is deleted, where notifications go), as hooks and
# commands. Every key is optional; one left out takes the default below. The file: --config PATH (first on the
# command line), else $PVEBAKERY_CONFIG, else the first of CONFIG_DEFAULTS that exists, else none (every default):
# CONFIG_DEFAULT, in the cluster filesystem (one file for every node), then CONFIG_OLD, the per-node path of releases
# before it, so an existing install keeps working. With both there, CONFIG_DEFAULT wins and `check` warns.
# Loading is strict: one document, no aliases, no key twice, no unknown key, each value checked (ConfigError names
# the file and line), at most CONFIG_MAX bytes. It's as trusted as the code (its hooks run as root): keep it where
# only root can write. The environment overrides a few keys (CONFIG_ENV), for tests: PVEBAKERY_<name>.
# The three paths below take $PVEBAKERY_CONFIG_DEFAULT, _OLD and _MOUNT (the tests: a run of install.sh never reads
# the node's own /etc/pve).
CONFIG_NAME = "pvebakery.yaml"
CONFIG_DEFAULT = os.environ.get("PVEBAKERY_CONFIG_DEFAULT") or "/etc/pve/pvebakery/" + CONFIG_NAME
CONFIG_OLD = os.environ.get("PVEBAKERY_CONFIG_OLD") or "/etc/pvebakery/" + CONFIG_NAME
CONFIG_MOUNT = os.environ.get("PVEBAKERY_CONFIG_MOUNT") or "/etc/pve"   # pmxcfs: an empty directory on the root disk
#                                                                         while pve-cluster isn't running
CONFIG_MAX = 64 * 1024
ABS_PATH = re.compile(r"/[^\x00-\x1f\x7f]*")
ONE_LINE = re.compile(r"[^\x00-\x1f\x7f]+")
PVE_ID = re.compile(r"[a-z][a-z0-9_.-]*[a-z0-9]")   # a Proxmox storage id
PVE_TAG = re.compile(r"[a-z0-9_][a-z0-9_.+-]*")
PREFIX = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
NODE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
# Names that go into shell commands, systemd units and file names unquoted: no space, quote, $, ; or /.
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# A guest-side directory: absolute, at least two levels (a skip of <dir>/* in the baseline must never be all of
# /etc), each component starting with a letter, digit or _ (so never . or ..), nothing a shell would read.
GUEST_DIR = re.compile(r"/[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+")
# Directories in /etc the integrity baseline must never skip: where root's code, logins, schedules, trust and package
# sources live (a file planted there is the drift the audit exists to see). guest.config_dir, which the baseline
# skips with one level of it (and its secrets, always <config_dir>/secrets), is one directory directly in /etc
# (/etc/<name>) that isn't one of these (a pattern's `*` is the rest of one part). The shape keeps it out of nested hook
# directories; this list keeps <name> off the system's own. Best effort. Alpine's (apk's keys and repositories,
# OpenRC's runlevels, service settings and local.d scripts, BusyBox crond's crontabs and periodic jobs) are here too.
NEVER_SKIP = ("/etc/acpi", "/etc/alternatives", "/etc/apk", "/etc/apparmor", "/etc/apparmor.d", "/etc/apt",
              "/etc/audit", "/etc/bash_completion.d", "/etc/binfmt.d", "/etc/ca-certificates", "/etc/cloud",
              "/etc/conf.d", "/etc/console-setup", "/etc/containers", "/etc/credstore", "/etc/credstore.encrypted",
              "/etc/cron.*", "/etc/crontabs", "/etc/dbus-1",
              "/etc/default", "/etc/depmod.d", "/etc/dhcp", "/etc/dnf", "/etc/docker", "/etc/dpkg",
              "/etc/environment.d",
              "/etc/grub.d", "/etc/gss", "/etc/init.d", "/etc/initramfs", "/etc/initramfs-tools", "/etc/iptables",
              "/etc/kernel", "/etc/ld.so.conf.d", "/etc/letsencrypt", "/etc/libvirt", "/etc/local.d",
              "/etc/logrotate.d",
              "/etc/modprobe.d", "/etc/modules-load.d", "/etc/needrestart", "/etc/netplan", "/etc/network",
              "/etc/networkd-dispatcher", "/etc/NetworkManager", "/etc/nftables.d", "/etc/pam.d", "/etc/periodic",
              "/etc/perl",
              "/etc/pkcs11", "/etc/pki", "/etc/polkit-1", "/etc/ppp", "/etc/profile.d", "/etc/python*", "/etc/qemu",
              "/etc/qemu-ga", "/etc/rc*.d", "/etc/resolvconf", "/etc/rpm", "/etc/rsyslog.d", "/etc/runit",
              "/etc/runlevels",
              "/etc/security", "/etc/selinux", "/etc/skel", "/etc/ssh", "/etc/ssl", "/etc/sudoers.d", "/etc/supervisor",
              "/etc/sv", "/etc/sysconfig", "/etc/sysctl.d", "/etc/systemd", "/etc/sysusers.d", "/etc/tmpfiles.d",
              "/etc/udev", "/etc/ufw", "/etc/update-motd.d", "/etc/X11", "/etc/xdg", "/etc/yum", "/etc/yum.repos.d",
              "/etc/zsh")
# Directories users inside a guest can write to: a guest directory (root writes secrets there) is never under one.
USER_WRITABLE = ("/run/lock", "/run/screen", "/run/shm", "/run/user")
# A recipe's baselineSkip pattern (schema): a file its launch, or the guest's own service, writes after the build, which
# the integrity baseline then leaves out so an audit doesn't call it drift. Only under guest.config_dir, the site's own
# directory: an allow-list, where a deny-list of the system's directories (NEVER_SKIP) could never name every one whose
# files root runs or loads. config_dir is already checked against NEVER_SKIP (a directory directly in /etc), and every
# build fails if a package in the image owns it or anything under it (integrity.check_config_dir_unowned). The baseline
# already skips config_dir/* and its secrets/* (not config_dir's own entry, which every build makes 0755 and root's);
# a pattern reaches the levels below. Below config_dir
# a directory's name may hold match_skip's `*` and `?` too (a launch hook's tree: `<config_dir>/app/*/*`), which never
# match `/`: each wildcard directory stands for exactly one level, so a pattern still names files at known depths, never
# a whole tree. config_dir itself is matched literally. No part below config_dir may be named like a directory of code
# (CODE_DIR), and match_skip never skips a path any part of which is (whatever a wildcard matched). That's names only: a
# skip can't tell code from data otherwise, and whatever it matches goes unaudited, so code a launch hook writes belongs
# in the image (rebuild, don't patch). No directory starts with `.` (so never `.` or `..`). No whitespace: a baseline
# records its skips separated by spaces.
SKIP_PATTERN = re.compile(r"(?:/[A-Za-z0-9_*?][A-Za-z0-9_.*?-]*)+/[A-Za-z0-9_.*?-]+")
CODE_DIR = re.compile(r"s?bin|lib(?:32|64|x32|exec)?", re.I)


def skip_pattern_problem(p):
    """Why <p> can't be a recipe's baselineSkip pattern (SKIP_PATTERN, under guest.config_dir), or None if it can."""
    if not isinstance(p, str) or not SKIP_PATTERN.fullmatch(p):
        return ("an absolute path, each directory and the file name letters, digits, _ . - and the wildcards * and ?, "
                "a directory not starting with .")
    d, _, f = p.rpartition("/")
    if f in (".", ".."):
        return "the file name can't be . or .."
    base = GUEST_CONFIG_DIR
    if d != base and not d.startswith(base + "/"):
        return (f"not under guest.config_dir ({base}, no wildcards in it), the only directory a recipe's baselineSkip "
                f"may name")
    for part in d[len(base):].split("/")[1:]:
        if CODE_DIR.fullmatch(part):
            return f"{part} is named like a directory of code (bin, sbin, lib, lib32, lib64, libx32, libexec)"
    return None


# The sshd drop-in naming a container's host keys ends -host-key.conf, so it never takes the name of a drop-in a package
# or the image ships (which pvebakery would overwrite, and the baseline would stop auditing).
HOST_KEY_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,46}-host-key\.conf")
# A seal drop-in must sort after a site's or a package's own (journald applies drop-ins in file name order, across
# /etc, /run and /usr/lib, and the last to set a key wins; they're usually <NN>-<name>.conf): it starts zz-.
SEAL_FILE = re.compile(r"zz-[A-Za-z0-9_.-]{1,56}\.conf")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")   # a tree's names (components, recipes, …) and a source's
PARENTS = {n: p.kind for n, p in parentdefs.BUILTIN.items()}   # parent image → recipe kind (built in: parentdefs)
# Source names kept for built-in parents and security indexes, present and future: any name starting with a distro
# prefix or ending in -security (a site's own source can't take a name a later built-in one needs). The prefixes are
# each built-in parent's distribution and -, in parentdefs.BUILTIN's order, so a new parent's distribution is kept too.
RESERVED_SOURCE_PREFIXES = tuple(dict.fromkeys(f"{p.distro}-" for p in parentdefs.BUILTIN.values()))
RESERVED_SOURCE_SUFFIX = "-security"
# The dependency sources a recipe can resolve ({resolve: <source>[, field: <field>]}) are the site's: `sources`, each
# with one of these types: (its keys, its optional keys, the fields a recipe can name, version first).
#   apt: the newest version of `package` in an apt Packages index (`index`, an https URL).
#   github-release: `repo`'s latest release (api.github.com): its tag v<x.y.z> (or <x.y.z>) as the version, and the
#   sha256 GitHub records for its asset named `asset` ({version} substituted); `notes_sha`: a marker whose
#   "<!-- BEGIN SHA <marker> -->" line in the release notes, if there is one, must agree.
SOURCE_TYPES = {
    "apt": (("index", "package"), (), ("version",)),
    "github-release": (("repo", "asset"), ("notes_sha",), ("version", "sha256")),
}
# A secret source's type: (required keys, optional keys). command: an argv run as root with the ref, printing the
# value; file: a YAML file of ref: value, for testing only (it warns wherever it's used).
SECRET_SOURCE_TYPES = {"command": (("argv",), ("timeout", "env")), "file": (("path",), ())}
SECRET_TIMEOUT = 30        # seconds, a command's default
SECRET_TIMEOUT_MAX = 120
SECRET_ENV_FIXED = ("PATH", "HOME", "LANG")   # secretsrc's fixed environment, which env can't override
SECRET_ENV_CREDENTIAL = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY|CREDENTIAL", re.I)
SOURCE_VALUES = {
    "index": (re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/[A-Za-z0-9._~/%+-]*"), "an https URL"),
    "package": (re.compile(r"[a-z0-9][a-z0-9+.-]+"), "a Debian package name"),
    "repo": (re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"), "a GitHub owner/name"),
    "asset": (re.compile(r"(?:[A-Za-z0-9_.+-]|\{version\})+"), "a file name, {version} its only field"),
    "notes_sha": (re.compile(r"[A-Za-z0-9_.-]+"), "a marker (letters, digits, _ . -) or null"),
}
# Each key (dotted: storage.dataset is `storage: {dataset: …}`): its default and its check (_cfg_check). A check that
# takes None accepts null.
CONFIG = {
    # The tree (components/, recipes/, …, launch-hooks/): --root overrides it.
    "tree": ("/etc/pvebakery/tree", "path"),
    # The pipeline's ZFS dataset on every node (store, lib and log beneath it), its mountpoint (null: / + dataset, ZFS's
    # default), its quota, the Proxmox dir storage on …/store, and the zfspool storage for build instances' and guests'
    # disks (must be a zfspool: the export reads the zvol or subvol directly).
    "storage.dataset": ("rpool/pvebakery", re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9_.:-]+)+")),
    "storage.base": (None, ("path", None)),
    "storage.quota": ("50G", re.compile(r"[1-9][0-9]*[KMGT]?")),
    "storage.pve_id": ("pvebakery", PVE_ID),
    "storage.disk": ("local-zfs", PVE_ID),
    # The cluster's state in the cluster filesystem (state.json, guests.json, holds.json, run.json, …) and the
    # per-recipe records `distribute` writes; the secrets launch templates and testSecrets name.
    "state.dir": ("/etc/pve/priv/pvebakery/lib", "path"),
    "state.records": ("/etc/pve/priv/pvebakery", "path"),
    "secrets.dir": ("/etc/pve/priv/pvebakery/secrets", "path"),
    # Secret sources (SECRET_SOURCE_TYPES), by name: what a launch template's {source, ref, as} secrets are read from
    # instead of a file in secrets.dir (secretsrc); none by default.
    "secrets.sources": ({}, "secret_sources"),
    # Images are <image_prefix>-<recipe>-<x.y.z>-<build>; a guest's notes say "<note_prefix>-image: <image>" (and
    # "<note_prefix>-rollback: …"), which an audit of running guests can read too. Build instances carry tags.build
    # (nothing else is ever destroyed), guests tags.guest, template VMs tags.template. snippet: the cloud-init user
    # data in the storage's snippets/; component_dir: where a component's files are unpacked in a build instance (under
    # /tmp or /var/tmp, which the seal empties, so they never stay in the image).
    "naming.image_prefix": ("img", PREFIX),
    "naming.note_prefix": ("pvebakery", PREFIX),
    "naming.tags.build": ("pvebakery-build", PVE_TAG),
    "naming.tags.guest": ("pvebakery-guest", PVE_TAG),
    "naming.tags.template": ("pvebakery-template", PVE_TAG),
    "naming.snippet": ("pvebakery-user.yml", FILE_NAME),
    "naming.component_dir": ("/tmp/pvebakery-components", ("guest_dir", "/tmp/", "/var/tmp/")),
    "naming.user_agent": ("pvebakery", ONE_LINE),
    # Fixed names pvebakery writes, so a site moving to pvebakery can keep its own (each one word, shell-safe):
    # temp_suffix: a file written in a guest goes to <path><temp_suffix> first, then is renamed over <path>.
    # host_key_dropin: the sshd drop-in in /etc/ssh/sshd_config.d naming a container's host keys. seal_dropin: the
    # build container's runtime journald drop-in (/run/systemd/journald.conf.d). data_label: a VM's data volume's ext4
    # label (at most 16 characters: ext4's limit), in its fstab. created_marker: the file at a data volume's root
    # holding when it was made. baseline_header: a baseline's first line is "# <baseline_header> baseline v3" (v4
    # with skip-shm rules).
    # unit_prefix: the systemd units the daily run starts (<unit_prefix>@<pipeline>.service,
    # <unit_prefix>-refresh.service) and the transient ones a refresh starts (<unit_prefix>-handover-…,
    # <unit_prefix>-reapply-…), and the ssl-cert.service drop-in a container image may get (<unit_prefix>-early.conf,
    # integrity.strip_snakeoil; integrity.purge_ssl_cert removes it, and an older prefix's if it's unchanged).
    # instance_prefix: build and test instances are <instance_prefix>-<pipeline>-<n>-build and -test. log_prefix:
    # pvebakery's errors and warnings and its summary lines start "<log_prefix>: ", and its HA and replication
    # comments and a warm pool's clean snapshot say it too.
    "naming.temp_suffix": (".pvebakery-new", re.compile(r"\.[A-Za-z0-9][A-Za-z0-9_-]{0,31}")),
    "naming.host_key_dropin": ("pvebakery-host-key.conf", HOST_KEY_FILE),
    "naming.seal_dropin": ("zz-pvebakery-seal.conf", SEAL_FILE),   # starts zz-: sorts last
    "naming.data_label": ("pvebakery-data", re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,15}")),
    "naming.created_marker": (".pvebakery-created", re.compile(r"\.?[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")),
    "naming.baseline_header": ("pvebakery", WORD),
    "naming.unit_prefix": ("pvebakery", PREFIX),
    "naming.instance_prefix": ("bake", PREFIX),
    "naming.log_prefix": ("pvebakery", WORD),
    # Inside guests: the directory a guest's config files go in by convention (a template's `files`), whose secrets
    # subdirectory pvebakery writes a guest's secrets in (0600, root's; guest.secrets_dir, not a key of its own: always
    # <config_dir>/secrets); both skipped one level deep by the integrity baseline, as they're written at launch. And
    # where a test instance gets its testSecrets (under /run: a tmpfs, gone with it).
    "guest.config_dir": ("/etc/pvebakery", ("guest_dir", "/etc/")),
    "guest.test_secrets_dir": ("/run/pvebakery/secrets", ("guest_dir", "/run/")),
    # The zone refreshWindow (and the once-a-day warnings' day) is read in and the timers run in: an IANA name;
    # null: the node's own.
    "timezone": (None, ("zone", None)),
    "refresh.replicate_schedule": ("*/15", ONE_LINE),
    "warn.source_down_days": (2, "days"),
    "warn.image_max_days": (35, "days"),
    # The longest a build or a refresh runs once it holds its lock (jobs.JOB_MAX): the build and refresh units'
    # start limit is this plus the waits for its locks and a build's time to publish (jobs.job_limit), and another node
    # that can't ask about a job treats it as finished only once that limit and the units' stop limit have passed
    # (jobs.job_stale_after), so they move together.
    "jobs.max_minutes": (240, "minutes"),
    # How many builds may run at the same time, each of another recipe (jobs.MAX_BUILDS). The units' limits move with it
    # too: above 1, a build may wait for room beside another (room.ROOM_WAIT).
    "jobs.max_builds": (1, "builds"),
    # Which node runs the jobs (builds, refreshes, distribution, the cache, the timers'). Exactly one of: node: that
    # node's name; check: a command, exit 0 on that node, 1 on any other, anything else "can't tell". Neither set: no
    # node runs them (they refuse and say so): the default, so a cluster never has two runners by accident. Fails
    # closed: a check that can't tell (missing, another exit, a crash, a timeout) means not this node, and the daily run
    # alerts. no_line (optional, with check): exit 1 is a plain "no" only with one stderr line fully matching it, whose
    # two groups are this node and the holder (the same name in both is "can't tell"); null: any exit 1 is a plain no.
    "runner.node": (None, ("node", None)),
    "runner.check": (None, ("argv", None, ())),
    "runner.no_line": (None, ("no_line", None)),
    # Where notifications go. slack: the first webhook URL in dir/webhook_file (an alert tries alerts_webhook_file
    # first); command: run with {"level": "alert"|"info", "text": …} as JSON on stdin; none: only the journal.
    "notify.backend": ("none", ("choice", "none", "slack", "command")),
    "notify.slack.dir": ("/etc/pvebakery", "path"),
    "notify.slack.webhook_file": ("slack-webhook", FILE_NAME),
    "notify.slack.alerts_webhook_file": ("slack-webhook-alerts", ("name", None)),
    "notify.command": (None, ("argv", None, ())),
    # after_readback: run (as root, retried every 30 s while it exits 75) after a refresh read a key back from a guest,
    # so whatever consumes that key picks it up; exit 76: someone else will. export_journal: before a refresh deletes
    # a guest's disk, on the disk's node, to copy its journal out; prune_journals: the lifecycle's prune of those, on
    # each node. archive: once per image the lifecycle is about to delete, on one node, which then deletes it
    # everywhere only once the hook exits 0; restore: `restore-image` fetches an archived image back ({dest} and
    # {baseline} required: where it writes the image and its baseline). Null (the default): not run.
    "hooks.after_readback": (None, ("argv", None, ())),
    "hooks.export_journal": (None, ("argv", None, ("vol", "guest", "image"))),
    "hooks.prune_journals": (None, ("argv", None, ())),
    "hooks.archive": (None, ("argv", None, ("image", "path", "kind", "manifest", "baseline"))),
    "hooks.restore": (None, ("argv", None, ("image", "dest", "kind", "manifest", "baseline"), ("dest", "baseline"))),
    # What messages tell an operator to run.
    "hints.refresh": ("pvebakery refresh {name}", ("hint", "name")),
    "hints.refresh_force": ("pvebakery refresh --force {name}", ("hint", "name")),
    "hints.redeploy": ("run hooks.after_readback again", ("hint",)),
    "hints.ha_stop": ("ha-manager set vm:{vmid} --state stopped", ("hint", "vmid")),
    # The dependency sources recipes resolve, by name (SOURCE_TYPES); none by default. The parents are built in.
    "sources": ({}, "sources"),
}
# Keys the environment overrides (tests): PVEBAKERY_<name>.
CONFIG_ENV = {"tree": "ROOT",
              "storage.base": "BASE",
              "state.dir": "STATE_DIR",
              "state.records": "RECORDS_DIR",
              "secrets.dir": "SECRETS_DIR",
              "notify.slack.dir": "WEBHOOKS"}


class ConfigError(Exception):
    """pvebakery.yaml can't be used. str() is "<file>:<line>: <what>" (no line when the file can't be read)."""


class _ConfigLoader(yaml.SafeLoader):
    """PyYAML's safe loader, less aliases: every value is what it says where it says it."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.composer.ComposerError(None, None, "aliases aren't allowed", self.peek_event().start_mark)
        return super().compose_node(parent, index)


class _SiteLoader(_ConfigLoader):
    """The site config's: a value it can't read is named, with why. Not for a secrets file (secretsrc.py), whose errors
    never quote it."""
    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep)
        except (ValueError, KeyError, AttributeError, TypeError) as e:   # !!int x, or a date with a month 13
            raise yaml.constructor.ConstructorError(None, None, f"a value it can't read ({type(e).__name__}: {e})",
                                                    node.start_mark) from None


def _cfg_err(path, node, what):
    return ConfigError(f"{path}:{node.start_mark.line + 1}: {what}")


def _cfg_path(value):
    """Is <value> an absolute path other than /? Normalised first: rstrip("/") would make // the empty string, which a
    command takes as the current directory."""
    return isinstance(value, str) and bool(ABS_PATH.fullmatch(value)) and bool(os.path.normpath(value).strip("/"))


def _cfg_check(path, key, node, value):
    """<value> (from <node>) for <key>, checked; raises ConfigError."""
    check = CONFIG[key][1]
    if isinstance(check, tuple) and value is None and None in check:
        return None
    if isinstance(check, re.Pattern):
        if not isinstance(value, str) or not check.fullmatch(value):
            raise _cfg_err(path, node, f"{key}: {value!r} isn't a valid value (must match {check.pattern})")
        return value
    kind = check if isinstance(check, str) else check[0]
    if kind == "path":
        if not _cfg_path(value):
            raise _cfg_err(path, node, f"{key}: an absolute path other than /, not {value!r}")
        return value.rstrip("/")
    if kind == "guest_dir":
        if not isinstance(value, str) or not GUEST_DIR.fullmatch(value) or not value.startswith(check[1:] or ("/",)):
            raise _cfg_err(path, node, f"{key}: an absolute path at least two levels deep"
                                       f"{' under ' + ' or '.join(check[1:]) if check[1:] else ''}, each part letters, "
                                       f"digits and "
                                       f"_ . - (not starting with .), not {value!r}")
        parts = value.split("/")
        for d in ("/".join(parts[:i]) for i in range(2, len(parts) + 1)):
            hit = next((n for n in NEVER_SKIP if n.count("/") == d.count("/") and fnmatch.fnmatchcase(d, n)),
                       None)
            if hit:
                raise _cfg_err(path, node, f"{key}: {value} is, or is under, {hit}, which the integrity baseline must "
                                           f"never skip: use a directory of your own (/etc/<name>)")
            if d in USER_WRITABLE:
                raise _cfg_err(path, node, f"{key}: {value} is under {d}, which users in the guest can write to")
        if key == "guest.config_dir" and value.count("/") != 2:   # its secrets are always <config_dir>/secrets
            raise _cfg_err(path, node, f"{key}: a directory directly in /etc (/etc/<name>), not {value!r}")
        if key == "guest.config_dir" and CODE_DIR.fullmatch(value[5:]):   # the baseline never skips under one
            raise _cfg_err(path, node, f"{key}: {value} is named like a directory of code (bin, sbin, lib, lib32, "
                                       f"lib64, libx32, libexec), which the integrity baseline never skips")
        return value
    if kind == "name":
        if not isinstance(value, str) or not FILE_NAME.fullmatch(value):
            raise _cfg_err(path, node, f"{key}: a file name, not {value!r}")
        return value
    if kind == "days":
        if type(value) is not int or not 1 <= value <= 3650:
            raise _cfg_err(path, node, f"{key}: a whole number of days (1-3650), not {value!r}")
        return value
    if kind == "minutes":
        if type(value) is not int or not 60 <= value <= 1440:
            raise _cfg_err(path, node, f"{key}: a whole number of minutes (60-1440), not {value!r}")
        return value
    if kind == "builds":
        if type(value) is not int or not 1 <= value <= 8:
            raise _cfg_err(path, node, f"{key}: a whole number of builds (1-8), not {value!r}")
        return value
    if kind == "choice":
        if value not in check[1:]:
            raise _cfg_err(path, node, f"{key}: one of {', '.join(c for c in check[1:] if c)}, not {value!r}")
        return value
    if kind == "node":
        if not isinstance(value, str) or not NODE_NAME.fullmatch(value):
            raise _cfg_err(path, node, f"{key}: a node name, not {value!r}")
        return value
    if kind == "zone":
        try:
            zoneinfo.ZoneInfo(value)
        except (TypeError, ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
            raise _cfg_err(path, node, f"{key}: an IANA zone name (Europe/Berlin, UTC), not {value!r}") from None
        return value
    if kind == "argv":
        _cfg_argv(path, key, node, value, check[2], "or null")
        required = check[3] if len(check) > 3 else ()
        missing = [f for f in required if not any("{" + f + "}" in a for a in value)]
        if missing:
            raise _cfg_err(path, node, f"{key}: the command needs the field(s) "
                                       f"{', '.join('{' + f + '}' for f in missing)}")
        return value
    if kind == "no_line":
        try:
            rx = re.compile(value) if isinstance(value, str) else None
        except (re.error, OverflowError, RecursionError):   # a repeat count too large, groups nested too deeply
            rx = None
        if rx is None or rx.groups != 2:
            raise _cfg_err(path, node, f"{key}: a regular expression with two groups (this node, the holder) or null")
        return value
    if kind == "hint":
        try:
            # Plain fields only: a conversion or a format ({name!x}, {name:d}) could fail when hint() fills it in
            ok = (isinstance(value, str) and ONE_LINE.fullmatch(value)
                  and all(f is None or f in check[1:] and not spec and conv is None
                          for _, f, spec, conv in string.Formatter().parse(value)))
        except ValueError:   # an unmatched { or }
            ok = False
        if not ok:
            raise _cfg_err(path, node, f"{key}: one line of text whose fields are only "
                                       f"{', '.join('{' + f + '}' for f in check[1:]) or 'none'}, as written here "
                                       f"(no ! or : in one)")
        return value
    raise AssertionError(key)


def _cfg_argv(path, key, node, value, known, alt):
    """<value> checked as a command: a list of one-line strings, an absolute path first, fields only from <known>.
    <alt>: what else the key takes, for the message."""
    if (not isinstance(value, list) or not value
            or not all(isinstance(a, str) and ONE_LINE.fullmatch(a) for a in value)):
        raise _cfg_err(path, node, f"{key}: a command as a list of strings ([/path/to/cmd, arg, …]) {alt}".rstrip())
    if not os.path.isabs(value[0]):
        raise _cfg_err(path, node, f"{key}: the command's first word must be an absolute path, not {value[0]!r}")
    fields = {f for a in value for f in re.findall(r"{([^{}]*)}", a)}
    if fields - set(known):
        raise _cfg_err(path, node, f"{key}: unknown field(s) {', '.join(sorted(fields - set(known)))} "
                                   f"(known: {', '.join(known) or 'none'})")
    return value


def _cfg_pairs(path, node, where):
    """[(key node, key, value node)] of the mapping <node>; a key twice or not a plain name raises."""
    if not isinstance(node, yaml.MappingNode):
        raise _cfg_err(path, node, f"{where}: expected a mapping (key: value lines)")
    out, seen = [], set()
    for knode, vnode in node.value:
        k = knode.value if isinstance(knode, yaml.ScalarNode) else None
        if not isinstance(k, str) or k in seen:
            raise _cfg_err(path, knode, f"{where}.{k}: set twice" if k in seen else f"{where}: keys must be plain names")
        seen.add(k)
        out.append((knode, k, vnode))
    return out


def _cfg_sources(path, loader, node):
    """`sources`: {name: {type, …}}, each checked against SOURCE_TYPES and SOURCE_VALUES; raises ConfigError."""
    if isinstance(node, yaml.ScalarNode) and loader.construct_object(node) is None:
        return {}
    out = {}
    for knode, name, vnode in _cfg_pairs(path, node, "sources"):
        w = f"sources.{name}"
        if not NAME.fullmatch(name):
            raise _cfg_err(path, knode, f"{w}: a source's name is lower-case letters, digits and -")
        if name in PARENTS:
            raise _cfg_err(path, knode, f"{w}: {name} is a parent image, built in; name the source something else")
        if name in parentdefs.SECURITY:
            raise _cfg_err(path, knode, f"{w}: {name} is a built-in security index's name (the daily run's record "
                                        f"and alert); name the source something else")
        if name.startswith(RESERVED_SOURCE_PREFIXES):
            prefixes = ", ".join(RESERVED_SOURCE_PREFIXES[:-1]) + " or " + RESERVED_SOURCE_PREFIXES[-1]
            raise _cfg_err(path, knode, f"{w}: names starting with {prefixes} are "
                                        f"kept for built-in parents and security indexes; name the source "
                                        f"something else")
        if name.endswith(RESERVED_SOURCE_SUFFIX):
            raise _cfg_err(path, knode, f"{w}: names ending in {RESERVED_SOURCE_SUFFIX} are kept for built-in security "
                                        f"indexes; name the source something else")
        spec = {k: (kn, vn) for kn, k, vn in _cfg_pairs(path, vnode, w)}
        if "type" not in spec:
            raise _cfg_err(path, vnode, f"{w}: missing type (one of {', '.join(SOURCE_TYPES)})")
        kind = loader.construct_object(spec["type"][1])
        if not isinstance(kind, str) or kind not in SOURCE_TYPES:
            raise _cfg_err(path, spec["type"][1], f"{w}.type: one of {', '.join(SOURCE_TYPES)}, not {kind!r}")
        required, optional, _ = SOURCE_TYPES[kind]
        missing = [k for k in required if k not in spec]
        if missing:
            raise _cfg_err(path, vnode, f"{w}: missing {', '.join(missing)} (type {kind})")
        src = {"type": kind, **dict.fromkeys(optional)}
        for k, (kn, vn) in spec.items():
            if k == "type":
                continue
            if k not in required + optional:
                raise _cfg_err(path, kn, f"unknown key {w}.{k} (type {kind} has: "
                                         f"{', '.join(('type',) + required + optional)})")
            value = loader.construct_object(vn, deep=True)
            rx, what = SOURCE_VALUES[k]
            if not (value is None and k in optional) and not (isinstance(value, str) and rx.fullmatch(value)):
                raise _cfg_err(path, vn, f"{w}.{k}: {what}, not {value!r}")
            src[k] = value
        out[name] = src
    return out


def _cfg_secret_sources(path, loader, node):
    """`secrets.sources`: {name: {type, …}}, each checked against SECRET_SOURCE_TYPES; raises ConfigError. A command's
    argv has {ref} as a whole argument at least once (a ref is never split or pasted into another word) and may have
    {guest}; its env adds non-secret variables only (SECRET_ENV_*): a guard against mistakes, not a boundary."""
    if isinstance(node, yaml.ScalarNode) and loader.construct_object(node) is None:
        return {}
    out = {}
    for knode, name, vnode in _cfg_pairs(path, node, "secrets.sources"):
        w = f"secrets.sources.{name}"
        if not NAME.fullmatch(name):
            raise _cfg_err(path, knode, f"{w}: a secret source's name is lower-case letters, digits and -")
        spec = {k: (kn, vn) for kn, k, vn in _cfg_pairs(path, vnode, w)}
        if "type" not in spec:
            raise _cfg_err(path, vnode, f"{w}: missing type (one of {', '.join(SECRET_SOURCE_TYPES)})")
        kind = loader.construct_object(spec["type"][1])
        if not isinstance(kind, str) or kind not in SECRET_SOURCE_TYPES:
            raise _cfg_err(path, spec["type"][1], f"{w}.type: one of {', '.join(SECRET_SOURCE_TYPES)}, not {kind!r}")
        required, optional = SECRET_SOURCE_TYPES[kind]
        missing = [k for k in required if k not in spec]
        if missing:
            raise _cfg_err(path, vnode, f"{w}: missing {', '.join(missing)} (type {kind})")
        src = {"type": kind}
        if kind == "command":
            src.update(timeout=SECRET_TIMEOUT, env={})
        for k, (kn, vn) in spec.items():
            if k == "type":
                continue
            if k not in required + optional:
                raise _cfg_err(path, kn, f"unknown key {w}.{k} (type {kind} has: "
                                         f"{', '.join(('type',) + required + optional)})")
            value = loader.construct_object(vn, deep=True)
            if k == "argv":
                _cfg_argv(path, f"{w}.argv", vn, value, ("ref", "guest"), "")
                if "{ref}" not in value[1:] or any("{ref}" in a and a != "{ref}" for a in value) \
                        or "{" in value[0]:
                    raise _cfg_err(path, vn, f"{w}.argv: {{ref}} as a whole argument at least once, never inside "
                                             f"another word, and no field in the command's first word")
            elif k == "timeout":
                if type(value) is not int or not 1 <= value <= SECRET_TIMEOUT_MAX:
                    raise _cfg_err(path, vn, f"{w}.timeout: a whole number of seconds (1-{SECRET_TIMEOUT_MAX}), "
                                             f"not {value!r}")
            elif k == "env":
                if isinstance(vn, yaml.MappingNode):   # a variable twice: PyYAML keeps the last one silently
                    _cfg_pairs(path, vn, f"{w}.env")
                value = {} if value is None else value
                if not isinstance(value, dict):
                    raise _cfg_err(path, vn, f"{w}.env: a mapping of variable: value")
                for var, v in value.items():
                    why = secret_env_problem(var, v)
                    if why:
                        raise _cfg_err(path, vn, f"{w}.env.{var}: {why}")
            elif k == "path":
                if not _cfg_path(value):
                    raise _cfg_err(path, vn, f"{w}.path: an absolute path other than /, not {value!r}")
            src[k] = value
        out[name] = src
    return out


def secret_env_problem(var, value):
    """Why <var>=<value> can't be in a secret source's env, or None if it can. Not a security boundary (the config is
    trusted as code): pvebakery.yaml isn't in /etc/pve/priv, and often lives in git, so no credential goes in it."""
    if not isinstance(var, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var):
        return "a variable's name is letters, digits and _"
    if not isinstance(value, str) or not ONE_LINE.fullmatch(value):
        return "a value is one line of text"
    if var in SECRET_ENV_FIXED or var.startswith("LD_"):
        return f"{var} is part of the fixed environment (PATH, HOME, LANG) or the loader's (LD_*): it can't be set"
    if SECRET_ENV_CREDENTIAL.search(var) and not (ABS_PATH.fullmatch(value) and len(value) > 1):
        return (f"{var} looks like a credential: only an absolute path to a file holding it may go here (the command "
                f"reads its credential itself, from a file under /etc/pve/priv/pvebakery/sources/)")
    if re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^/?#\s]*@", value):
        return "a URL with a user or password in it: pvebakery.yaml is no place for a credential"
    return None


def secret_source_paths(src):
    """Every path a secret source's words may name, absolute: each of its argv's words, its env's values and a file
    source's path from its first / on (an option joined to its value: -f/path, --x=/path, --x:/path; first, so an
    error names the path), and as it is (a relative one taken from /, the runner's working directory). load_config
    looks for secrets.dir anywhere in each and in where each resolves to (a symlink): a guard against mistakes, not
    a boundary."""
    words = list(src.get("argv") or []) + list((src.get("env") or {}).values()) + [src.get("path") or ""]
    return [p for w in words if w for p in ([w[w.index("/"):]] if "/" in w else []) + [os.path.join("/", w)]]


def _cfg_walk(path, loader, node, prefix, out):
    if not isinstance(node, yaml.MappingNode):
        raise _cfg_err(path, node, f"{prefix.rstrip('.') or 'the file'}: expected a mapping (key: value lines)")
    seen = set()
    for knode, vnode in node.value:
        k = knode.value if isinstance(knode, yaml.ScalarNode) else None
        key = prefix + str(k)
        if not isinstance(k, str) or k in seen:
            raise _cfg_err(path, knode, f"{key}: set twice" if k in seen else "keys must be plain names")
        seen.add(k)
        if key in CONFIG and CONFIG[key][1] == "sources":
            out[key] = _cfg_sources(path, loader, vnode)
        elif key in CONFIG and CONFIG[key][1] == "secret_sources":
            out[key] = _cfg_secret_sources(path, loader, vnode)
        elif key in CONFIG:
            out[key] = _cfg_check(path, key, vnode, loader.construct_object(vnode, deep=True))
        elif any(c.startswith(key + ".") for c in CONFIG):
            _cfg_walk(path, loader, vnode, key + ".", out)
        else:
            known = sorted({c[len(prefix):].split(".")[0] for c in CONFIG if c.startswith(prefix)})
            raise _cfg_err(path, knode, f"unknown key {key} (known: {', '.join(known)})")


def load_config(path):
    """{dotted key: value} for every key in CONFIG: <path>'s, else the default; None: the defaults only. Raises
    ConfigError."""
    out = {k: v for k, (v, _) in CONFIG.items()}
    if path is None:
        return _cfg_derived(out)
    try:
        with open(path, "rb") as f:
            data = f.read(CONFIG_MAX + 1)
    except OSError as e:
        raise ConfigError(f"{path}: can't read it ({type(e).__name__}: {e.strerror or e})") from None
    if len(data) > CONFIG_MAX:
        raise ConfigError(f"{path}: over {CONFIG_MAX // 1024} KiB")
    try:
        loader = _SiteLoader(data.decode("utf-8"))
        try:
            node = loader.get_single_node()
            if node is not None:
                _cfg_walk(path, loader, node, "", out)
        finally:
            loader.dispose()
    except UnicodeDecodeError:
        raise ConfigError(f"{path}: not UTF-8 text") from None
    except RecursionError:   # PyYAML composes recursively: a few hundred nested [ or { (fuzz_site_config)
        raise ConfigError(f"{path}:{loader.line + 1}: not YAML: nested too deeply") from None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ConfigError(f"{path}:{mark.line + 1 if mark else '?'}: not YAML: "
                          f"{getattr(e, 'problem', None) or e}") from None
    if out["notify.backend"] == "command" and not out["notify.command"]:
        raise ConfigError(f"{path}: notify.backend command needs notify.command")
    if out["runner.node"] and out["runner.check"]:
        raise ConfigError(f"{path}: runner: node or check, not both")
    if out["runner.no_line"] and not out["runner.check"]:
        raise ConfigError(f"{path}: runner.no_line goes with runner.check")
    # A source's own credential outside secrets.dir: a template can push anything in it into a guest.
    sdir = os.path.normpath(out["secrets.dir"])
    in_sdir = re.compile(f"(?:{re.escape(sdir)}|{re.escape(os.path.realpath(sdir))})(?:/|$)")
    for name, src in out["secrets.sources"].items():
        for p in secret_source_paths(src):
            try:
                real = os.path.realpath(p)
            except (OSError, ValueError):   # a NUL in it, a loop: the word as it is is still checked
                real = ""
            if in_sdir.search(os.path.normpath(p)) or in_sdir.match(real):
                raise ConfigError(f"{path}: secrets.sources.{name}: {p} is in secrets.dir ({sdir}), whose files any "
                                  f"launch template can push into a guest: keep a source's credential outside it "
                                  f"(by convention in /etc/pve/priv/pvebakery/sources/)")
    return _cfg_derived(out)


def _cfg_derived(out):
    """<out> plus the keys that follow from others: guest.secrets_dir is always <guest.config_dir>/secrets."""
    out["guest.secrets_dir"] = out["guest.config_dir"] + "/secrets"
    return out


def config_env(cfg, environ):
    """<cfg> with CONFIG_ENV's overrides from <environ> applied (tests). PVEBAKERY_RUNNER_CHECK is runner.check as shell
    words (empty: none); PVEBAKERY_RUNNER_NODE is runner.node (empty: none)."""
    cfg = dict(cfg)
    for key, name in CONFIG_ENV.items():
        if "PVEBAKERY_" + name in environ:
            cfg[key] = environ["PVEBAKERY_" + name]
    if "PVEBAKERY_RUNNER_CHECK" in environ:
        cfg["runner.check"] = shlex.split(environ["PVEBAKERY_RUNNER_CHECK"]) or None
    if "PVEBAKERY_RUNNER_NODE" in environ:
        cfg["runner.node"] = environ["PVEBAKERY_RUNNER_NODE"] or None
    return cfg


def config_defaults():
    """The paths searched when neither --config nor $PVEBAKERY_CONFIG names one, in order."""
    return (CONFIG_DEFAULT, CONFIG_OLD)


def cluster_fs_down():
    """Whether CONFIG_MOUNT is there but not the cluster filesystem: a plain directory (pve-cluster stopped), or a
    mount stat can't read (a crashed pmxcfs leaves one: ENOTCONN). No CONFIG_MOUNT at all (not a node): False."""
    try:
        os.stat(CONFIG_MOUNT)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return not os.path.ismount(CONFIG_MOUNT)


def config_path(argv, environ):
    """The config file: --config PATH or --config=PATH as <argv>'s first argument, else $PVEBAKERY_CONFIG (either must
    exist), else the first of config_defaults() that's there, else None (the defaults)."""
    if len(argv) > 2 and argv[1] == "--config":
        return argv[2]
    if len(argv) > 1 and argv[1].startswith("--config="):
        return argv[1].split("=", 1)[1]
    if environ.get("PVEBAKERY_CONFIG"):
        return environ["PVEBAKERY_CONFIG"]
    if cluster_fs_down():   # a search would miss CONFIG_DEFAULT
        raise ConfigError(f"{CONFIG_MOUNT} isn't mounted or can't be read (is pve-cluster running?): can't tell "
                          f"whether {CONFIG_DEFAULT} is there")
    return next((p for p in config_defaults() if os.path.exists(p)), None)


def is_default(path):
    """Whether <path> is the one the search finds (neither --config nor $PVEBAKERY_CONFIG), as a unit or another node
    would find it by itself, so it needn't be told: not CONFIG_OLD while CONFIG_DEFAULT is there."""
    if path is None:
        return False
    try:
        return os.path.abspath(path) == config_path([], {})
    except ConfigError:   # /etc/pve not mounted: name the path
        return False


def config_warnings(path):
    """What `check` and install.sh say about the config <path> this run read: a CONFIG_OLD left beside CONFIG_DEFAULT
    (never read, so an edit there does nothing)."""
    if path is not None and os.path.abspath(path) == CONFIG_DEFAULT and os.path.exists(CONFIG_OLD):
        return [f"{CONFIG_OLD} is never read while {CONFIG_DEFAULT} is there: remove it, on every node"]
    return []


def env(name, default):
    """A tool or path the tests point elsewhere: $PVEBAKERY_<name>, else <default>."""
    return os.environ.get("PVEBAKERY_" + name, default)


# Read once, at start: the constants below are made from it. Imported (the tests): $PVEBAKERY_CONFIG or the default.
try:
    CONFIG_FILE = config_path(pvebakery.ARGV or [], os.environ)   # pvebakery.ARGV: the entry's sys.argv, as a program
    CFG = config_env(load_config(CONFIG_FILE), os.environ)
except ConfigError as e:
    if pvebakery.ARGV is None:
        raise
    print(f"pvebakery: {e}", file=sys.stderr)
    sys.exit(2)
TZ = zoneinfo.ZoneInfo(CFG["timezone"]) if CFG["timezone"] else None   # None: the node's own zone


def hint(which, **fields):
    """An operator hint (hints.<which>) with its fields filled in."""
    return CFG["hints." + which].format(**fields)

# Everything the pipeline stores is on its own dataset on every node, never on `local` (the root filesystem):
# …/store is the Proxmox dir storage STORAGE (import, vztmpl, snippets); …/lib holds manifests, baselines and state;
# …/log the build logs and metrics. `storage` makes them; every other root command refuses to run unless all three
# are mounted (storage_ready): it never falls back to empty directories on the root disk.
TREE = CFG["tree"]   # the tree: --root sets it (cli), so launch hooks come from the same tree as everything else
DATASET = CFG["storage.dataset"]
POOL = DATASET.split("/")[0]   # the ZFS pool the dataset is in: `storage` checks it's imported first
BASE = CFG["storage.base"] or "/" + DATASET   # the pool's mountpoint + the dataset
# `check` fails any definition file that names `local` as a storage for the pipeline's own files (images, templates,
# snippets), or /var/lib/vz, outside comments: everything the pipeline keeps is on its own dataset.
LOCAL_NAMES = re.compile(r"\blocal:(import|vztmpl|snippets)\b|\bstorage\"?\s*[:=]\s*\"?local(?![\w-])|/var/lib/vz\b",
                         re.I)
QUOTA = CFG["storage.quota"]           # store, lib and log together
STORAGE = CFG["storage.pve_id"]        # parents and images in <STORAGE>:import (and :vztmpl)
STORE = BASE + "/store"
LIB = env("LIB", BASE + "/lib")
LOGS = env("LOGS", BASE + "/log")
IMPORT_DIR = env("IMPORT", STORE + "/import")   # <STORAGE>:import on this node
VZTMPL_DIR = env("VZTMPL", STORE + "/template/cache")   # <STORAGE>:vztmpl
IMAGE_PREFIX = CFG["naming.image_prefix"]   # an image file is <IMAGE_PREFIX>-<recipe>-<version>-<build>

# The library's state is the cluster's, not one node's: state.json, parents.json, guests.json, daily.json, run.json,
# waiting.json, backoff.json, testsecret-refs.json, holds.json and idle.json in /etc/pve/priv (the cluster filesystem:
# one copy for every node, a few KB, read-only without quorum), so whichever node is the runner has the same slots,
# workers and builds. Manifests and baselines (too big and too many for the cluster filesystem's 1 MiB per file and
# 128 MiB in all) stay in LIB on the runner and are copied to every node by `distribute`; run.lock, build.lock,
# build-<n>.lock, recipe-<recipe>.lock, library.lock and waiting.lock stay in LIB (locks on this node).
# Writes to the cluster's files go through cluster.py. A new file here goes in purge.STATE_FILES too.
CLUSTER_LIB = CFG["state.dir"]
STATE = env("STATE", CLUSTER_LIB + "/state.json")
# What `cache` put where, with the hash it checked.
PARENTS_RECORD = env("PARENTS", CLUSTER_LIB + "/parents.json")
# Only the runner builds, refreshes, distributes and caches (jobs.is_runner): runner.node or runner.check.
RUNNER_NODE = CFG["runner.node"]
RUNNER_CHECK = tuple(CFG["runner.check"] or ())
NOT_RUNNER = re.compile(CFG["runner.no_line"]) if CFG["runner.no_line"] else None
# JSON {source: {...}} in place of the network, so with no signature checked: only with the test flag set as well
SOURCES_FIXTURE = env("SOURCES", None) if env("TESTING", "") == "1" else None
PVESH = env("PVESH", "pvesh")
# Time limits: a VM parent is about 340 MB. The cache step as a whole gets CACHE_BUDGET seconds (each download at
# most DOWNLOAD_TIMEOUT, and never past the budget), so a slow mirror fails this step, not the whole run that
# called it.
CACHE_BUDGET = 600
DOWNLOAD_TIMEOUT = 300
# A node must have this much free in STORAGE (what the dataset's quota leaves) before a download or a copy, and a build
# this plus twice its disk: a quota filled half way fails the download, copy or build.
MIN_FREE_GIB = 10
# A setup failure that isn't recorded (BACKOFF_STEPS: no room, the parent not cached, the build node's staging or
# snippet; a testSecrets source that's down or said try again; a missing test secret, or a source's permanent failure,
# is recorded instead) waits this long before `run --due` or the daily run starts
# that pipeline again, so a node that stays short posts one alert every 6 h, not one per run.
# `run <name>` by hand doesn't wait.
BACKOFF_H = 6
BACKOFF = datetime.timedelta(hours=BACKOFF_H)
BACKOFF_STEPS = ("free space", "parent", "staging", "snippet", "test secrets source")
TASK_POLL = 5   # seconds between checks of a task pvesh handed back
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
# The subset of AWSTOE pvebakery runs; anything else (S3Download, …) is refused here and by the runner.
ACTIONS = {"ExecuteBash", "CreateFile", "CreateFolder", "SetFilePermissions", "Reboot"}
PHASES = ("build", "validate", "test")
ON_FAILURE = {"Abort", "Continue", "Ignore"}
PLACEHOLDER = re.compile(r"{{\s*([A-Za-z0-9_.]+)\s*}}")
# A component's own files: components/<name>/<x.y.z>/ beside its <x.y.z>.yml, unpacked into the instance at
# COMPONENT_DIR/<name>/ before each of its phases (AWSTOE would fetch them from S3). The seal empties /tmp, so they
# never stay in the image unless a step installs them. An agent/exec call's input-data is capped at 64 KiB by the
# Proxmox API (qemu-server PVE/API2/Qemu/Agent.pm: maxLength => 64 * 1024), so the archive goes in
# COMPONENT_CHUNK pieces, one call each, leaving 8 KiB for the upload script and the exec
# wrapper; the last call checks the whole archive's sha256 before anything is unpacked. COMPONENT_FILES_MAX only
# bounds the upload's time (about a second a call).
COMPONENT_DIR = CFG["naming.component_dir"]
AGENT_INPUT_MAX = 64 * 1024   # bytes of one agent/exec call's input-data
COMPONENT_CHUNK = 48 * 1024   # bytes of base64 per call
COMPONENT_FILES_MAX = 1024 * 1024   # bytes of base64: 22 calls
# The other way, a command's stdout comes back in one exec-status answer, and Proxmox VE 9 times that call out somewhere
# between 1 MB of output (6 s) and 3 MB (measured 2026-12-11, Proxmox VE 9): an Ubuntu 24.04 image's integrity baseline
# is about 5.7 MB. Output that can be that large (Instance.exec_large) goes to a file in the instance instead, read back
# AGENT_OUTPUT_CHUNK bytes per call (512 KiB as base64): about 15 calls for 5.7 MB, each tried again on an agent error
# (instance.READ_RETRIES).
AGENT_OUTPUT_CHUNK = 384 * 1024   # bytes of a file per exec, before base64
TIMEOUT = 20   # seconds per HTTP request
USER_AGENT = CFG["naming.user_agent"]


def non_ascii(text):
    """(character, line) of <text>'s first character that isn't ASCII, or None if there's none. Lines are counted at
    newlines only, as bash counts them (str.splitlines() would also split at U+2028 and lose it). Proxmox's agent code
    refuses input-data that isn't ASCII, so Instance.exec refuses such a script before it runs, and `check` refuses
    the parts of a VM's scripts it can see (schema.check_ascii_steps, check_ascii_commands)."""
    if text.isascii():
        return None
    n, line = next((n, ln) for n, ln in enumerate(text.split("\n"), 1) if not ln.isascii())
    return next(c for c in line if not c.isascii()), n


# Fixed names, as the site config sets them (naming.*): read at call time, so a test can patch one.
TEMP_SUFFIX = CFG["naming.temp_suffix"]
HOST_KEY_DROPIN = CFG["naming.host_key_dropin"]
SEAL_DROPIN = CFG["naming.seal_dropin"]
DATA_LABEL = CFG["naming.data_label"]
CREATED_MARKER = CFG["naming.created_marker"]
BASELINE_HEADER = CFG["naming.baseline_header"]
UNIT_PREFIX = CFG["naming.unit_prefix"]
INSTANCE_PREFIX = CFG["naming.instance_prefix"]
LOG_PREFIX = CFG["naming.log_prefix"]
GUEST_CONFIG_DIR = CFG["guest.config_dir"]

# The site's sources (pvebakery.yaml's `sources`, SOURCE_TYPES): a github-release is read from GITHUB_API.
SOURCES = CFG["sources"]
GITHUB_API = "https://api.github.com/repos/"
# The secret sources launch templates' {source, ref, as} secrets name (secretsrc), by name.
SECRET_SOURCES = CFG["secrets.sources"]
# Usable as {resolve: <source>[, field: <field>]} in a recipe: each source's fields, version first (the default).
RESOLVABLE = {name: SOURCE_TYPES[s["type"]][2] for name, s in SOURCES.items()}


class Invalid(Exception):
    pass
