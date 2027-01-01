"""pvebakery.integrity: security fixes trigger a rebuild (each parent's own security index), and the
integrity baseline, CVE scan and reset measurement of a build.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import contextlib
import gzip
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from pvebakery import common, config, distribution, instance, parentdefs, pve, upstream


# ---- security fixes trigger a rebuild; the integrity baseline -----------------------------------------------------
# VMs built here take no updates in place (rebuild, not patch): an image stays exactly what was tested, and an audit
# of running guests can compare a guest's system files to the image's baseline. Instead, when its parent's security
# index (parentdefs.SECURITY) holds a newer version of any package in a pipeline's newest image, that pipeline is due.
# Each pipeline is matched against its own parent's index only: a package's version in one distribution's archive
# says nothing about another's.

# System paths whose every entry is the baseline: each regular file's sha256, and every entry's type, mode, owner,
# group and symlink target (v2: a setuid bit, a unit symlinked from /var, a chown are drift too). Less what first boot
# and a refresh write by design, matched with match_skip(): `*` never matches `/`, so a pattern names files at one known
# depth, never a tree (`/etc/cloud/*` would hide /etc/cloud/cloud.cfg.d/, where a `bootcmd` runs as root on every boot),
# and never a path any part of which is named like code (config.CODE_DIR). Measured by comparing an image file against
# guests started from it and their clean snapshots, read as the audit reads them: first boot writes machine-id,
# hostname, hosts, cloud-init's netplan file, the host keys and /etc/shadow- (rewritten unchanged); a launch or refresh
# writes guest.config_dir/* and guest.secrets_dir/*. guest.config_dir's own entry isn't skipped: every build makes it,
# 0755 and root's (check_config_dir_unowned), so the image holds it, the baseline records it and an audit sees a chmod
# or chown of it; a launch's mkdir -p leaves it as it is. Nothing else: not passwd, shadow, group, gshadow or their
# other backups, subuid/subgid or sudoers.d, nor anything under /etc/cloud.
# Those two directories can't be, or be under, one the baseline must never skip: config.NEVER_SKIP.
# /var, /home, /srv and the data volume change by design and aren't in it.
BASELINE_PATHS = ("/usr", "/etc", "/boot", "/opt")
# The baseline's format, in its first line (`baseline v3`) and the manifest's `baseline.format`: 3 since match_skip's
# code rule, which an audit must apply to it (v2's layout, without that rule); 4 for a baseline with `# skip-shm:`
# rules, whose rule (match_skip_shm) an audit must apply too (v3's layout and rules, and that line). An audit that
# knows only v3 refuses a v4 baseline rather than read it by v3's rules. A baseline with no such rules (every image's
# but an AlmaLinux or Rocky Linux VM's) stays v3, byte for byte as before, so an audit that reads v3 still reads it.
BASELINE_FORMAT = 3
BASELINE_FORMAT_SHM = 4


def baseline_format(skip_shm):
    """The format of a baseline taken with the skip-shm rules <skip_shm>: v4 with any, v3 without."""
    return BASELINE_FORMAT_SHM if skip_shm else BASELINE_FORMAT
BASELINE_SKIP = ("/etc/machine-id", "/etc/hostname", "/etc/hosts", "/etc/netplan/50-cloud-init.yaml",
                 "/etc/ssh/ssh_host_*", config.GUEST_CONFIG_DIR + "/*",
                 config.CFG["guest.secrets_dir"] + "/*", "/etc/shadow-")
# The EFI system partition is FAT: its modes and owners come from mount options (the guest's fstab at build, the
# audit appliance's defaults), not the files, so only its entries' type and content count.
BASELINE_META_SKIP = ("/boot/efi",)
# A container's too: what Proxmox writes from the container's config at every start (pve-container's
# PVE/LXC/Setup/Debian.pm and Ubuntu.pm: the network, resolv.conf, and the timezone when one is set), beside the
# hostname and hosts above. The network file is the distribution's (BASELINE_SKIP_LXC_NET). And the sshd drop-in a
# launch or refresh writes with the host keys (guest.host_key_conf), which an audit of running containers checks
# exactly, with guest.config_dir and its secrets directory. /etc/fstab, /etc/adjtime, /etc/ld.so.cache and
# /etc/.pwd.lock are not skipped: none of them is what Proxmox writes at a start, and a skipped ld.so.cache or fstab
# could point root's code anywhere unseen.
BASELINE_SKIP_LXC = ("/etc/timezone", "/etc/resolv.conf", "/etc/ssh/sshd_config.d/" + config.HOST_KEY_DROPIN)
# Where Proxmox writes a container's network, by distribution: ifupdown's file on Debian; on Ubuntu (17.10 and
# later) systemd-networkd's, one file per interface named for it, and a container here has only eth0 (checked
# against pve-container's Setup/Base.pm and Ubuntu.pm, 2026-12-11); on AlmaLinux 10, NetworkManager's keyfile for
# eth0, and the HOSTNAME line in /etc/sysconfig/network, rewritten when that file is there (Setup/CentOS.pm, which
# Proxmox uses for AlmaLinux: from release 10 a keyfile, no network-scripts; checked 2026-12-16), and the same on Rocky
# Linux 10 (Setup.pm maps rocky to the same CentOS.pm, checked 2026-12-17); on Alpine, ifupdown's file as Debian's
# (Setup/Alpine.pm's setup_network is Debian's, with DHCPv6 made manual; its setup_init rewrites /etc/inittab's getty
# lines at every start, the same each time, so no drift; checked 2026-12-17); a distribution not
# here adds none. Its systemd preset (00-pve.preset) and console getty link are the same at every start, so they're no
# drift and not skipped.
BASELINE_SKIP_LXC_NET = {"debian": ("/etc/network/interfaces",), "ubuntu": ("/etc/systemd/network/eth0.network",),
                         "almalinux": ("/etc/NetworkManager/system-connections/eth0.nmconnection",
                                       "/etc/sysconfig/network"),
                         "rocky": ("/etc/NetworkManager/system-connections/eth0.nmconnection",
                                   "/etc/sysconfig/network"),
                         "alpine": ("/etc/network/interfaces",)}
# A VM's, beyond BASELINE_SKIP, by distribution: what its cloud-init writes at a guest's first boot that Debian's and
# Ubuntu's don't. On AlmaLinux, cloud-init renders the network as NetworkManager keyfiles, one per interface named
# for it (cloud-init-<interface>.nmconnection, matched by MAC), and NetworkManager writes /etc/resolv.conf itself, a
# file, not systemd-resolved's link. Rocky Linux 10's cloud image does the same (its first real build, 2026-12-17),
# and writes more files at first boot. None of them is skipped: cloud-init's NetworkManager drop-in,
# 30-cloud-init-ip6-addr-gen-mode.conf, and /etc/locale.conf, which EL's profile.d/lang.sh evaluates in login shells,
# are written by the seal with cloud-init's own content instead, which first boot rewrites unchanged, so an audit
# checks them by content (instance.NM_DROPIN_DNF, instance.LOCALE_DNF; https://github.com/sethkor/pvebakery/issues/189).
# kdump's initramfs:
# the seal masks kdump (instance.MASK_KDUMP). Nor is sqlite's shared-memory
# file beside rpm's database (/usr/lib/sysimage/rpm/rpmdb.sqlite-shm, made the first time rpm opens it): it's under a
# directory named like code, which match_skip's code rule never skips, so it has its own narrower rule instead
# (BASELINE_SKIP_SHM_VM_DISTRO). On Alpine, cloud-init renders the
# network as ifupdown's /etc/network/interfaces (its Alpine distro's renderer) and dhcpcd writes /etc/resolv.conf at
# each lease ("Generated by dhcpcd"; the 3.25 cloud image's first real build, 2026-12-17), and cloud-init writes
# /etc/udev/rules.d/70-persistent-net.rules at first boot (its ENI renderer): one rule pinning eth0's name to the
# guest's own MAC, so it differs in every guest. It's skipped by path: the baseline has no check of a skipped file's
# content, so an audit doesn't see a rule added there (a udev rule can RUN+= a program; root already). /etc/inittab is
# not skipped though it changes too: Alpine's initramfs rewrites its serial getty line at every boot from the kernel
# command line (autodetect_serial), the same line for the same serial hardware, small enough to tell from tampering
# by eye, and it runs commands as root at boot (https://github.com/sethkor/pvebakery/issues/173).
BASELINE_SKIP_VM_DISTRO = {"almalinux": ("/etc/NetworkManager/system-connections/cloud-init-*.nmconnection",
                                         "/etc/resolv.conf"),
                           "rocky": ("/etc/NetworkManager/system-connections/cloud-init-*.nmconnection",
                                     "/etc/resolv.conf"),
                           "alpine": ("/etc/network/interfaces", "/etc/resolv.conf",
                                      "/etc/udev/rules.d/70-persistent-net.rules")}
# A VM's SQLite shared-memory files, by distribution (`# skip-shm:`, format v4): the WAL index SQLite keeps beside a
# database in WAL mode, `<database>-shm`. rpm's database on AlmaLinux and Rocky Linux 10 is SQLite in WAL mode: the
# image holds rpmdb.sqlite-wal (empty) but no -shm (the seal removes the one the build's own reads left,
# instance.SEAL_DNF, unless a process still has the database open), and the first time anything in a guest opens the
# database (any `rpm -q`), SQLite makes rpmdb.sqlite-shm. Its bytes are the WAL's index and lock state, which SQLite
# rebuilds and rewrites as it uses the database, so the seal can't be relied on to leave bytes a guest's first open
# reproduces; a path skip does nothing there (it's under /usr/lib, and match_skip's code rule never skips a path there),
# and weakening the code rule would hide code. Measured on Rocky Linux 10 (its first real build, 2026-12-17,
# https://github.com/sethkor/pvebakery/issues/168); AlmaLinux 10 has the same rpm and the same database, so it's the
# same rule (a guest's audit passed with it, 2026-12-21). The -shm's mode, owner and group being its database's is
# SQLite's own behaviour (unixOpenSharedMemory), and that guest's file passed on it. An exact path, no wildcards
# (SHM_RULE), so it can't reach an executable or a library, and narrower than a skip: the baseline leaves that one path
# out, and an audit passes it only while it's a regular file whose mode, owner and group are exactly its database's as
# the baseline recorded them (SQLite gives the -shm its database's mode and, as root, its owner and group), and that
# mode has no execute, setuid, setgid or sticky bit, and its content is exactly a WAL index SQLite makes over an empty
# WAL (wal_index_empty), all a guest's rpm normally leaves while the database and its WAL match the baseline
# (match_skip_shm). Anything else there (a symlink, a directory, an executable, another owner or mode, other bytes, or
# no database in the baseline) is reported as usual. So root can keep next to nothing there: the bytes are fixed but
# for four read marks, each one of two values, and one random 4-byte salt.
# No container's: its image keeps the build's -shm (instance.SEAL_LXC_DNF doesn't remove it), and an AlmaLinux 10
# container's first `rpm -q` rewrote it with the same bytes, which an audit passed (measured 2026-12-21,
# https://github.com/sethkor/pvebakery/issues/189).
# Debian's and Ubuntu's dpkg database is plain files under /var/lib/dpkg, outside the baseline's paths, and Alpine's apk
# database isn't SQLite; an Alpine VM's or container's first boot wrote nothing there
# (https://github.com/sethkor/pvebakery/issues/173).
RPMDB_SHM = "/usr/lib/sysimage/rpm/rpmdb.sqlite-shm"
BASELINE_SKIP_SHM_VM_DISTRO = {"almalinux": (RPMDB_SHM,), "rocky": (RPMDB_SHM,)}
# A skip-shm rule: an absolute path ending -shm, no wildcards, no . or .. (an audit ignores any other).
SHM_RULE = re.compile(r"(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+-shm")
# An audit of running guests that applies match_skip_shm itself copies the next block, to wal_index_empty's end,
# unchanged, so both pass exactly the same bytes.
# SQLite's WAL index (https://www.sqlite.org/walformat.html): a skip-shm path passes only while its bytes are exactly
# the index of an empty WAL (wal_index_empty).
WAL_INDEX_SIZE = 32768                 # one 32 KiB block: the 136-byte header, then the first hash table
READMARK_NOT_USED = 0xFFFFFFFF         # SQLite's wal.c: a read mark no reader holds


def wal_checksum(data):
    """SQLite's WAL checksum (https://www.sqlite.org/fileformat2.html#checksum_algorithm) over <data>, 8 bytes at a
    time, as little-endian words: the index header's aCksum."""
    s1 = s2 = 0
    for x0, x1 in struct.iter_unpack("<II", data):
        s1 = (s1 + x0 + s2) & 0xFFFFFFFF
        s2 = (s2 + x1 + s1) & 0xFFFFFFFF
    return struct.pack("<II", s1, s2)


# An empty WAL's index header: iVersion 3007000, isInit 1, every other field 0 (no frames, no salts, no page size or
# count), then aCksum over those 40 bytes.
WAL_INDEX_HDR = struct.pack("<IIIBBHIIIIII", 3007000, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0)
WAL_INDEX_HDR += wal_checksum(WAL_INDEX_HDR)
# The same header after one checkpoint that restarts the WAL (wal.c's walRestartHdr) has two salts at bytes 32 to 39:
# the first goes from 0 to 1 (big-endian), the second is random.
WAL_RESTARTED_SALT0 = b"\0\0\0\1"


def wal_index_empty(data):
    """Whether <data>, a -shm file's bytes, is exactly a WAL index SQLite makes over a database whose WAL is empty
    (https://www.sqlite.org/walformat.html): one 32 KiB block (an index grows only past 4062 frames); both copies of
    the header the same, either WAL_INDEX_HDR (little-endian: x86-64's and arm64's byte order) or that header with
    WAL_RESTARTED_SALT0, any second salt and the checksum over them; nBackfill and read mark 0 zero; read marks 1 to 4
    each 0 or READMARK_NOT_USED (recovery and a restart set them differently, and so do SQLite versions); the lock
    bytes, nBackfillAttempted, the rest of the header and every byte after it zero (no frames: an empty hash table).
    That is what a guest's rpm leaves while its database and WAL match the baseline (a write changes one of them,
    which is reported anyway): the first open after the last close truncates the file and recovers the index from the
    WAL, which must be empty in the image (no frames: one holding old frames gives an index with their salts and
    count, so every guest would report the file). If that first open is read-only (`rpm -q`), it stays so, with no
    salts. A read-write one that changes nothing (`rpm --initdb`) ends with one wal_checkpoint(TRUNCATE), which sets
    the salts.
    A first salt above 1 is refused: it takes another such checkpoint while some process still has the database open,
    since the next first open sets the salts back to 0. A guest caught like that reports the file until then (noise,
    never a pass).
    Checked against SQLite 3.55's own -shm (2026-12-18), and on an AlmaLinux 10 guest, whose SQLite is 3.46
    (2027-01-02): no salts after a read-only open, salts after a read-write one. None, or anything else, is False."""
    if not isinstance(data, bytes) or len(data) != WAL_INDEX_SIZE:
        return False
    restarted = WAL_INDEX_HDR[:32] + WAL_RESTARTED_SALT0 + data[36:40]   # only the second salt is <data>'s
    restarted += wal_checksum(restarted)
    marks = struct.unpack_from("<4I", data, 104)
    return (data[:96] in (WAL_INDEX_HDR * 2, restarted * 2) and not any(data[96:104])
            and all(m in (0, READMARK_NOT_USED) for m in marks) and not any(data[120:]))
# A container image that keeps ssl-cert (PURGE_SSL_CERT: something in it depends on it) holds a snakeoil
# certificate and key that each guest replaces at its first boot: Proxmox's create (pve-container's Setup/Debian.pm,
# Ubuntu's too: snakeoil_fixup) deletes the key and installs a first-boot unit that makes a new pair, named for the
# guest's hostname; or holds none (STRIP_SNAKEOIL removed them), and the package's own ssl-cert.service makes the
# guest's. Per-guest key material, skipped by name. Its subject-hash link in /etc/ssl/certs changes with it,
# and its name is the hash (`<8 hex>.<n>`): a path pattern narrow enough for it, `/etc/ssl/certs/????????.?`, would
# also hide every CA's hash link there, so it's skipped by its target instead (BASELINE_SKIP_LINKS_SNAKEOIL): a symlink
# directly in /etc/ssl/certs, named like a hash link (`????????.*`), whose target is exactly the snakeoil certificate,
# relative or absolute. OpenSSL trusts a certificate in that directory only through its hash link, so this skip is what
# lets root in a guest put a CA of its own in the snakeoil certificate's place unseen by an audit
# (docs/threat-model.md).
BASELINE_SKIP_SNAKEOIL = ("/etc/ssl/certs/ssl-cert-snakeoil.pem", "/etc/ssl/private/ssl-cert-snakeoil.key")
BASELINE_SKIP_LINKS_SNAKEOIL = ("/etc/ssl/certs/????????.*->ssl-cert-snakeoil.pem",
                                "/etc/ssl/certs/????????.*->/etc/ssl/certs/ssl-cert-snakeoil.pem")
# A link skip is `<pattern>-><target>`: a symlink whose path matches <pattern> (match_skip's rule) and whose target is
# exactly <target>. Built-in only; a recipe's baselineSkip names paths. Recorded in the baseline (`# skip-link:`) and
# the manifest (`baseline.skipLinks`), as the path skips are, so an audit applies exactly the same ones.
# A recipe adds its own with `baselineSkip:`, what its launch or the guest's service writes after the build (checked
# by config.skip_pattern_problem). A baseline records the skips it was taken with (`# skip:`), so an audit uses those.


def keeps_ssl_cert(vm, packages):
    """A container image whose package list (<packages>, "name version" lines) still holds ssl-cert: its snakeoil
    pair, and their hash link, differ in every guest."""
    return not vm and any(x.split(" ", 1)[0] == "ssl-cert" for x in packages)


def baseline_skip(recipe, vm, packages=()):
    """The baseline's skip list for <recipe> (its document): a VM's or a container's built-in skips (a container's
    network file its parent's distribution's, and the snakeoil pair when <packages>, the image's "name version"
    lines, still hold ssl-cert), then the recipe's own baselineSkip patterns. A distribution with no network file in
    BASELINE_SKIP_LXC_NET adds none, and one not in BASELINE_SKIP_VM_DISTRO adds nothing to a VM's."""
    distro = parentdefs.BUILTIN[recipe["parent"]].distro
    net = BASELINE_SKIP_LXC_NET.get(distro, ())
    lxc = BASELINE_SKIP_VM_DISTRO.get(distro, ()) if vm else net + BASELINE_SKIP_LXC
    if keeps_ssl_cert(vm, packages):
        lxc += BASELINE_SKIP_SNAKEOIL
    return BASELINE_SKIP + lxc + tuple(recipe.get("baselineSkip") or ())


def baseline_skip_links(vm, packages=()):
    """The baseline's link skips (`<pattern>-><target>`): the snakeoil certificate's hash link in a container image
    that keeps ssl-cert (keeps_ssl_cert), else none."""
    return BASELINE_SKIP_LINKS_SNAKEOIL if keeps_ssl_cert(vm, packages) else ()


def baseline_skip_shm(recipe, vm):
    """The baseline's SQLite shared-memory rules (`# skip-shm:`): a VM's, its parent's distribution's
    (BASELINE_SKIP_SHM_VM_DISTRO), else none."""
    distro = parentdefs.BUILTIN[recipe["parent"]].distro
    return BASELINE_SKIP_SHM_VM_DISTRO.get(distro, ()) if vm else ()


def _order(c):
    """dpkg's character order: ~ sorts before everything, letters before non-letters."""
    if c == "~":
        return -1
    if c.isdigit():
        return 0
    if c.isalpha():
        return ord(c)
    return ord(c) + 256


def _cmp_part(a, b):
    """dpkg's comparison of an upstream version or a revision."""
    i = j = 0
    while i < len(a) or j < len(b):
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ca = _order(a[i]) if i < len(a) and not a[i].isdigit() else 0
            cb = _order(b[j]) if j < len(b) and not b[j].isdigit() else 0
            if ca != cb:
                return -1 if ca < cb else 1
            i += 1
            j += 1
        da = ""
        while i < len(a) and a[i].isdigit():
            da += a[i]
            i += 1
        db = ""
        while j < len(b) and b[j].isdigit():
            db += b[j]
            j += 1
        if int(da or 0) != int(db or 0):
            return -1 if int(da or 0) < int(db or 0) else 1
    return 0


def deb_split(v):
    """(epoch, upstream, revision) the way dpkg splits a version: the epoch ends at the first ':', the revision starts
    after the last '-'. ValueError for a version dpkg wouldn't take."""
    epoch, _, rest = v.partition(":") if ":" in v else ("0", "", v)
    up, _, rev = rest.rpartition("-") if "-" in rest else (rest, "", "")
    if not (re.fullmatch(r"[0-9]*", epoch) and re.fullmatch(r"[0-9][A-Za-z0-9.+~:-]*", up)
            and re.fullmatch(r"[A-Za-z0-9.+~]*", rev)):
        raise ValueError(f"not a Debian version: {v!r}")
    return int(epoch or 0), up, rev


def deb_cmp(a, b):
    """-1, 0 or 1 like `dpkg --compare-versions a lt|eq|gt b`. ValueError for a version dpkg wouldn't take."""
    ea, ua, ra = deb_split(a)
    eb, ub, rb = deb_split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    return _cmp_part(ua, ub) or _cmp_part(ra, rb)


def parse_packages(text, name="security index"):
    """{package: newest version} from a Packages index (<name>, for the log)."""
    out = {}
    for d in upstream.parse_stanzas(text):
        p, v = d.get("package"), d.get("version")
        if not (p and v):
            continue
        try:
            if p not in out and deb_split(v) or p in out and deb_cmp(v, out[p]) > 0:
                out[p] = v
        except ValueError:   # one stanza dpkg wouldn't take: the rest of the index still counts
            print(f"{config.LOG_PREFIX}: {name}: {p} {v!r} isn't a Debian version; skipped", file=sys.stderr)
    return out


def security_index(name):
    """Security index <name>'s packages ({package: newest version}), read from each of its urls (one per archive
    component) as one index. Raises when any of them can't be read or parsed: daily() alerts on that, the other callers
    treat it as no index (nothing is due for it), so a component that can't be read never counts as "no fixes"."""
    if config.SOURCES_FIXTURE:
        with open(config.SOURCES_FIXTURE, encoding="utf-8") as f:
            return json.load(f).get(name)
    feed = parentdefs.SECURITY[name]
    fam = FAMILIES[feed.family]
    index = {}
    for url in feed.urls:
        part = fam.parse_index(upstream.fetch_raw(url), name, url)
        if len(part) < feed.minimum:   # a security archive lists hundreds: an empty parse is a format change
            raise ValueError(f"{url} parsed to {len(part)} packages")
        for p, v in part.items():
            if p not in index or fam.cmp(v, index[p]) > 0:
                index[p] = v
    return index


PACKAGES_MAX = 256 << 20   # bytes one Packages.xz may decompress to (noble-security universe's: 8 MB, 2026-12-27)


def unxz_capped(data, limit):
    """The one xz stream <data> decompressed, or ValueError: over <limit> bytes (a small xz can decompress to
    gigabytes), cut short, damaged, or with anything after it."""
    import lzma
    d = lzma.LZMADecompressor()
    try:
        out = d.decompress(data, limit + 1)
    except lzma.LZMAError as e:
        raise ValueError(f"not a whole xz stream ({e})") from None
    if len(out) > limit:
        raise ValueError(f"over {limit} bytes decompressed")
    if not d.eof:
        raise ValueError("the xz stream is cut short")
    if d.unused_data:
        raise ValueError("data after the xz stream")
    return out


def deb_index(data, name, url=None):
    """{package: newest version} from one xz-compressed apt Packages file (<data>, its bytes; <name>, for the log;
    <url>, where it came from, unused: the file is the whole index)."""
    return parse_packages(unxz_capped(data, PACKAGES_MAX).decode("utf-8", "replace"), name)


def transient(e):
    """An unreachable archive (it comes back), not one that answers with something this code can't read."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout))


def try_security_index(name):
    """security_index(<name>), or None and the error (printed for the caller's log) when it can't be had."""
    try:
        return security_index(name), None
    except instance.BuildFailed:   # systemd stopping the run (pipeline.stopped), not the index
        raise
    except Exception as e:   # unreachable or unreadable: say so, build nothing for it
        print(f"{config.LOG_PREFIX}: {name} unreadable ({type(e).__name__}: {e})", file=sys.stderr)
        return None, e


def security_name(tree, name):
    """The name of the security index pipeline <name> is matched against: its recipe's parent's."""
    rn, _, rv = tree["pipelines"][name]["recipe"].partition("/")
    return parentdefs.security_of(tree["recipes"][rn][rv]["parent"]).name


def family_name(tree, name):
    """The package family (FAMILIES) pipeline <name>'s images are of: its recipe's parent's."""
    rn, _, rv = tree["pipelines"][name]["recipe"].partition("/")
    return parentdefs.BUILTIN[tree["recipes"][rn][rv]["parent"]].family


def security_names(tree, pipelines):
    """The security indexes <pipelines> (names in <tree>) are matched against, sorted."""
    return sorted({security_name(tree, n) for n in pipelines})


def security_fixes(manifest, index, tried=None, family="deb"):
    """The packages in <manifest>'s image with a newer version in the security archive: [(pkg, have, fixed)],
    compared as package family <family> (FAMILIES) orders versions.
    <tried> is {pkg: version} a build already tried and couldn't take (security_tried): left out, so a fix the image
    can't have (a component's pin, a package that isn't installed) doesn't rebuild it on every apply. A version that
    doesn't parse is skipped with a line, never an exception: `run --due` must always finish. A package listed at
    more than one version (rpm's installonly kernels) is matched at its newest, the one the image boots."""
    cmp = FAMILIES[family].cmp
    newest = {}
    for line in manifest.get("packages") or []:
        p, _, have = line.partition(" ")
        if p not in newest or not newest[p]:
            newest[p] = have
            continue
        try:
            if have and cmp(have, newest[p]) > 0:
                newest[p] = have
        except ValueError:   # one of the two doesn't parse: keep the one that does (skipped below if neither does)
            try:
                cmp(newest[p], newest[p])
            except ValueError:
                newest[p] = have
    out = []
    for p, have in newest.items():
        fixed = (index or {}).get(p)
        if not fixed or not have or (tried or {}).get(p) == fixed:
            continue
        try:
            if cmp(fixed, have) > 0:
                out.append((p, have, fixed))
        except ValueError as e:
            print(f"{config.LOG_PREFIX}: {manifest.get('image')}: {p}: {e}; skipped", file=sys.stderr)
    return out


def pending_security(tree, indexes, state=None):
    """{pipeline: [(pkg, have, fixed)]} for every pipeline whose newest image has a security fix waiting in its own
    parent's security index that no build tried yet. <indexes> is {index name: {package: version}, or None when it
    couldn't be read}. A pipeline whose index is missing or None maps to None: plan() can't tell whether its failed
    build's fixes are still the same, and nothing is due for that index."""
    manifests = distribution.newest_manifests(tree)
    out = {}
    for name, p in tree["pipelines"].items():
        index = (indexes or {}).get(security_name(tree, name))
        if not index:
            out[name] = None
            continue
        ms = manifests.get(p["recipe"].split("/")[0]) or []
        tried = ((state or {}).get(name) or {}).get("securityTried")
        fixes = security_fixes(ms[0], index, tried, family_name(tree, name)) if ms else []
        if fixes:
            out[name] = fixes
    return out


def fix_set(fixes):
    """[(pkg, have, fixed)] as the {pkg: fixed} a state record keeps."""
    return {p: fx for p, _, fx in fixes or []}


def security_tried(pkgs, index, before, seen=None, family="deb"):
    """After a good build: the fixes its image still lacks (the image couldn't take them), kept in its state record
    so they don't make it due again; a newer fix for the same package does. Without an index: what was kept before.
    <seen> is {pkg: {versions}} the build instance's apt offered (apt_seen): a fix it didn't offer (a mirror behind
    the index we read) wasn't tried, so it's left out and the next run builds for it again.
    None (apt couldn't be asked): every fix still lacking counts as tried, as before. <family>: the image's package
    family (FAMILIES), whose order the versions are compared in."""
    if index is None:
        return before or {}
    lacking = fix_set(security_fixes({"packages": pkgs}, index, family=family))
    if seen is None:
        return lacking
    return {p: fx for p, fx in lacking.items() if fx in seen.get(p, ())}


DEB_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]+")   # Debian policy 5.6.1: what a package name may hold


def apt_seen(b, pkgs, index, log):
    """{pkg: {versions}} that the build instance's own apt knows for each package whose security fix the image still
    lacks: `apt-cache madison`, after the upgrade and before the seal. {} when nothing is lacking; None when apt
    couldn't be asked (security_tried then keeps its old rule). A name that fails DEB_NAME isn't asked and counts as
    seen, so as tried. The deb family's seen check (FAMILIES)."""
    if not index:
        return None
    lacking = fix_set(security_fixes({"packages": pkgs}, index, family="deb"))
    names = sorted(p for p in lacking if DEB_NAME.fullmatch(p))
    # A name Debian couldn't have issued never reaches apt's command line; it counts as tried (as before this check),
    # so it can't make the pipeline due on every run.
    odd = {p: lacking[p] for p in lacking if p not in names}
    if odd:
        log.line(f"build: {', '.join(sorted(odd))}: not a Debian package name; not asked of apt, counted as tried")
    if not names:
        return {p: {v} for p, v in odd.items()}
    code, out, err = b.exec("set -e\napt-cache madison " + " ".join(names) + "\n", 120)
    if code != 0 or instance.stdout_cut(b):
        why = common.tail(err or out, 2) if code != 0 else "its output cut by the guest agent"
        log.line(f"build: apt-cache madison failed ({why}); the fixes the image lacks count as tried")
        return None
    seen = {p: {v} for p, v in odd.items()}
    for line in (out or "").splitlines():   # "  bash | 5.2.37-2+deb13u1 | http://… trixie-security/main amd64 Packages"
        parts = [x.strip() for x in line.split("|")]
        if len(parts) >= 2 and parts[0] in names:
            seen.setdefault(parts[0], set()).add(parts[1])
    missed = [f"{p} {v}" for p, v in lacking.items() if p in names and v not in seen.get(p, ())]
    if missed:
        log.line(f"build: apt here doesn't offer {', '.join(missed)} yet (a mirror behind the security index): "
                 f"not recorded as tried, so the next run builds for it")
    return seen


def baseline_script():
    """Two base64 lines, of the BASELINE_PATHS the instance has: the gzip'd `sha256sum` of every regular file, then
    every entry's metadata, NUL-separated (`<type> <mode> <uid> <gid>`, path, symlink target). Skips are applied
    afterwards (record_baseline), with the audit's own matching rule, not find's -path (whose `*` matches `/`)."""
    paths = " ".join(BASELINE_PATHS)
    return ("set -euo pipefail\n"   # a find or sha256sum failing partway fails the step: never a partial baseline
            # Only the paths the image has: Proxmox VE's Alpine container template has no /boot (first real build,
            # 2026-12-17), and find fails on a missing start point. The header still names every path, so an audit
            # reads one the image lacks as empty: anything there later is new.
            f"paths=(); for p in {paths}; do if [[ -e $p || -L $p ]]; then paths+=(\"$p\"); fi; done\n"
            # None at all: fail, never let find walk its default `.` instead.
            f"(( ${{#paths[@]}} )) || {{ echo 'baseline: none of {paths} exist' >&2; exit 1; }}\n"
            # No -xdev: the audit's libguestfs mounts every filesystem in the guest's fstab, the EFI system partition
            # at /boot/efi included, so the baseline covers the same files (and the ESP, a classic place to hide).
            'sums=$(find "${paths[@]}" -type f -print0 | sort -z | xargs -0 -r sha256sum | gzip -9 | base64 -w0)\n'
            'meta=$(find "${paths[@]}" -printf \'%y %m %U %G\\0%p\\0%l\\0\' | gzip -9 | base64 -w0)\n'
            'printf \'%s\\n%s\\n\' "$sums" "$meta"\n')


def match_skip(path, patterns):
    """<path> matches one of <patterns>: fnmatch's `*` and `?`, except that neither matches `/` (a wildcard in a
    directory's name stands for exactly one level; both match a leading `.`), and never a path any part of which is
    named like a directory of code (config.CODE_DIR, any case: `/x/*/*` skips `/x/app/a.py` but neither `/x/lib/a.py`
    nor the entry `/x/app/lib`, which could be a symlink to code elsewhere), whatever the pattern: no skip matches a
    path under a directory named like code (names only: it can't tell code from data otherwise). An audit of running
    guests matches a baseline's skips by its own version's rules: a v3 or v4 one's exactly this way (a v4 one's
    `# skip-shm:` paths by match_skip_shm), a v2 one's without the code rule."""
    for p in patterns:
        rx = "".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in p)
        if re.fullmatch(rx, path, re.S):
            # The code rule depends on the path alone, not the pattern: no other pattern could skip it either.
            return not any(config.CODE_DIR.fullmatch(d) for d in path.split("/"))
    return False


def match_skip_link(path, target, rules):
    """Symlink <path> with target <target> matches one of <rules> (`<pattern>-><target>`): its path matches the
    pattern (match_skip) and its target is exactly the rule's. An audit must apply a baseline's `# skip-link:` rules
    the same way, to symlinks only."""
    for r in rules:
        pat, _, want = r.partition("->")
        if target == want and match_skip(path, (pat,)):
            return True
    return False


def match_skip_shm(path, head, rules, recorded, data):
    """An audit's rule for a baseline's `# skip-shm:` paths (format v4): the guest's entry <path>, whose metadata is
    <head> (`<type> <mode> <uid> <gid>`, as find printed it) and whose content is <data> (bytes; None if the audit
    didn't read it, which never passes), passes unreported only when <path> is exactly one of <rules> (a SHM_RULE, so
    no wildcards, compared as a string: no other file of that name, nothing else in that directory), it's a regular
    file whose mode, owner and group are exactly those <recorded> (the baseline's own metadata, path → head) holds for
    its database, <path> less `-shm`, itself a regular file there with no execute, setuid, setgid or sticky bit, and
    <data> is exactly an empty WAL's index (wal_index_empty). An audit need read only a regular file of WAL_INDEX_SIZE
    bytes. Anything else at <path> is drift, reported as usual."""
    if path not in rules or not SHM_RULE.fullmatch(path):
        return False
    db = recorded.get(path[:-len("-shm")])
    if db is None:
        return False
    t, mode, uid, gid = head.split(" ")
    dt, dmode, duid, dgid = db.split(" ")
    return (t == dt == "f" and int(mode, 8) == int(dmode, 8) and not int(dmode, 8) & ~0o666
            and (uid, gid) == (duid, dgid) and wal_index_empty(data))


def sum_name(line):
    """The file name in one `sha256sum` line (bytes): unescaped when the line starts with a backslash (coreutils writes
    a newline, a carriage return and a backslash in a name as \\n, \\r and \\\\)."""
    name = line.partition(b"  ")[2]
    if line.startswith(b"\\"):
        name = re.sub(rb"\\(.)", lambda m: {b"n": b"\n", b"r": b"\r"}.get(m.group(1), m.group(1)), name)
    return name.decode("utf-8", "surrogateescape")


def meta_records(data):
    """[(head, path, target)] from find's NUL-separated `<type> <mode> <uid> <gid>`, path, target triples."""
    parts = data.split(b"\0")
    if parts[-1] != b"" or (len(parts) - 1) % 3:
        raise ValueError("metadata records that don't come in threes")
    out = []
    for i in range(0, len(parts) - 1, 3):
        head = parts[i].decode()
        if not re.fullmatch(r"[fdlcbps] [0-7]{1,4} [0-9]+ [0-9]+", head):
            raise ValueError(f"a metadata record that doesn't parse: {head[:40]!r}")
        out.append((head, parts[i + 1], parts[i + 2]))
    return out


# guest.config_dir, and so its secrets subdirectory, is skipped by the baseline one level deep: it must be the site's
# own, never a directory a package in the image owns or ships files in (its files would go unaudited). Checked in the
# build instance once its packages are final, before the baseline: dpkg -S on the directory and on its secrets, then
# on anything under it (dpkg's pattern `*` matches `/`). dpkg -S exits 0 when found (stdout: "<pkg>[, …]: <path>" or
# "diversion by <pkg> …" lines; warnings on stderr), 1 when not, 2 on an error (an unreadable database). The script's
# exit 0: no package; 5: owned (stdout: the owner lines); 3: no dpkg here; 4: dpkg failed (its stderr passes
# through); anything else, the exec wrapper's own failures included: can't tell. A deb parent (Debian, Ubuntu)
# always has dpkg, so a missing one fails closed too (an rpm parent's is OWNED_CHECK_RPM). Unowned, the directory is
# then made, or set, 0755 and root's, whatever a component left, so the image holds it with a known mode and the
# baseline records it (BASELINE_SKIP skips only what's in it): exit 6 when it's there but isn't a directory (a symlink
# included), 7 when that fails. 00755, not 0755: GNU chmod keeps a directory's setuid and setgid bits unless the mode
# has a fifth digit.
OWNED_CHECK = """set -u
command -v dpkg >/dev/null || { echo "no dpkg in the image" >&2; exit 3; }
dir=@DIR@
for p in "$dir" "$dir/secrets" "$dir/*"; do
  rc=0
  out=$(dpkg -S "$p") || rc=$?
  if [ $rc -gt 1 ]; then exit 4; fi
  out=$(printf '%s\n' "$out" | grep -v '^local diversion' | head -n 3)
  if [ $rc -eq 0 ] && [ -n "$out" ]; then printf '%s\n' "$out"; exit 5; fi
done
if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then exit 6; fi
mkdir -p "$dir" && chown 0:0 "$dir" && chmod 00755 "$dir" || exit 7
exit 0
"""


def check_config_dir_unowned(inst, log, cfg_dir=None, family="deb"):
    """Raises BuildFailed if a package in <inst> owns guest.config_dir (or its secrets, or anything under it), or if
    that can't be told. The baseline would skip that package's files there. Unowned, the directory is made or set
    0755 and root's, for the baseline to record; one that isn't a directory, or can't be set, fails the build too.
    <family>: the image's package family (FAMILIES), whose owned check runs."""
    d = cfg_dir or config.GUEST_CONFIG_DIR
    fam = FAMILIES[family]
    code, out, err = inst.exec(fam.owned_check.replace("@DIR@", shlex.quote(d)), 120, "config dir")
    if code == 0:
        log.line(f"build-config-dir: no package owns {d}; it's 0755 and root's in the image")
        return
    if code in (6, 7):
        raise instance.BuildFailed("build", "config dir", f"guest.config_dir {d} " + (
            "is in the image but isn't a directory (a symlink?)" if code == 6 else
            "couldn't be made 0755 and root's" + (f": {common.tail(err, 2)}" if err else "")))
    if code == 5:
        lines = [x for x in out.strip().split("\n") if x]
        first = lines[0] if lines else "?"
        pkg = first.split()[2] if first.startswith("diversion by ") else first.partition(":")[0]
        raise instance.BuildFailed("build", "config dir", f"guest.config_dir {d} belongs to package {pkg} in the image "
                                   f"({'; '.join(lines)}): the baseline would skip its files there; set "
                                   f"guest.config_dir to a directory of the site's own, then run this pipeline "
                                   f"again by hand with pvebakery run (a config change alone doesn't start a build)")
    why = {3: f"no {fam.owner_tool.split()[0]} in the image", 4: f"{fam.owner_tool} failed",
           None: "timed out"}.get(code, f"exit {code}")
    raise instance.BuildFailed("build", "config dir", f"can't tell whether a package owns guest.config_dir {d} ({why}"
                               f"{': ' + common.tail(err, 2) if err and code not in (None, 3) else ''})")


# The image's packages, "name version" per line. Installed ones only (status i: ii, or hi for one on hold): one in the
# config-files state (rc) lists its old version, and a security fix for it could never reach the image (a rebuild on
# every apply). Status-Abbrev is three characters (wanted, status, error flag), then the format's space.
PACKAGE_LIST = ("set -o pipefail\n"
                "dpkg-query -W -f '${db:Status-Abbrev} ${Package} ${Version}\\n' | sed -n 's/^.i. //p'\n")

# Rebuild, not patch: nothing in an image updates itself, unless the recipe sets keepAutoUpdates: true (no_updates).
# unattended-upgrades (if the parent has it) is purged; apt's timers are each disabled and masked, one at a time (one
# `systemctl disable` naming a unit that isn't there disables none), with any wants link left removed by hand, and their
# services masked. Masked, not only disabled: a launched guest's first boot (pct create, or a refresh, deletes its
# machine-id) applies systemd's presets, which re-enabled the disabled timers on both Proxmox's Ubuntu 24.04 template
# (24.04-2, seen 2026-12-11) and its Debian 13 template (13.6-1, seen 2026-12-14); a masked unit is never preset.
# apt-listchanges' timer runs its service hourly until it has made its database, which then disables the timer: a change
# to /etc on every guest an hour after it starts. Debian's archive keys stay, so a build's own apt full-upgrade still
# works.
NO_UPDATES = """set -eu
export DEBIAN_FRONTEND=noninteractive
if dpkg-query -W -f '${Status}' unattended-upgrades 2>/dev/null | grep -q installed; then
  apt-get -o DPkg::Lock::Timeout=600 purge -y -q unattended-upgrades
fi
for u in apt-daily.timer apt-daily-upgrade.timer apt-listchanges.timer; do
  systemctl disable --now "$u" 2>/dev/null || true
  systemctl mask "$u"
  rm -f /etc/systemd/system/*.wants/"$u"
done
systemctl mask apt-daily.service apt-daily-upgrade.service
"""
# What an Ubuntu parent (both: the cloud image and Proxmox's container template) adds beyond apt's (NO_UPDATES,
# which also purges unattended-upgrades: its cloud image has it, enabled through 20auto-upgrades, which the purge
# removes). The units in its cloud image (24.04, checked 2026-12-11; 26.04's has these timers too, from its file
# list, checked 2026-12-17) that fetch from the network by themselves and write on every guest: base-files'
# motd-news, update-notifier-common's download and motd timers, ubuntu-pro-client's timer and the services its apt
# hook starts (the ESM cache, apt news), and fwupd's metadata refresh; and the login message's
# check for a new release (ubuntu-release-upgrader-core), off through its own setting. Masked, not purged: ubuntu-server
# depends on update-notifier-common and motd-news-config, and a purge would take it with them. The container template
# lacks some of these units (update-notifier, fwupd), and one `systemctl disable` naming a unit that isn't there
# disables none of them: so one unit at a time, and `mask` takes a unit that isn't there. The timers are masked too,
# as apt's are (NO_UPDATES), so a launched guest's first boot can't preset them on again; a wants link disable couldn't
# remove is removed by hand.
NO_UPDATES_UBUNTU = """for u in motd-news.timer \\
    update-notifier-download.timer update-notifier-motd.timer ua-timer.timer fwupd-refresh.timer; do
  systemctl disable --now "$u" 2>/dev/null || true
  systemctl mask "$u"
  rm -f /etc/systemd/system/*.wants/"$u"
done
systemctl mask motd-news.service update-notifier-download.service update-notifier-motd.service ua-timer.service \\
  esm-cache.service apt-news.service fwupd-refresh.service
if [ -f /etc/update-manager/release-upgrades ]; then
  sed -i 's/^Prompt=.*/Prompt=never/' /etc/update-manager/release-upgrades
fi
"""
# snapd refreshes its snaps by itself, which no rebuild records, and drifts the baseline: purged unless the recipe sets
# keepSnapd: true. A purge that would take any other package with it fails the build instead, so it never removes
# something a component installed: keep snapd (keepSnapd: true) or drop what needs it.
PURGE_SNAPD = """export DEBIAN_FRONTEND=noninteractive
if dpkg-query -W -f '${Status}' snapd 2>/dev/null | grep -qx 'install ok installed'; then
  sim=$(apt-get -s -o Debug::NoLocking=1 purge snapd)   # a failed simulation stops the step (set -e)
  others=$(printf '%s\\n' "$sim" | awk '($1 == "Purg" || $1 == "Remv") && $2 != "snapd" {print $2}')
  if [ -n "$others" ]; then
    echo "purging snapd would also remove: $(echo $others); set keepSnapd: true in the recipe or drop what needs it" >&2
    exit 1
  fi
  apt-get -o DPkg::Lock::Timeout=600 purge -y -q snapd
  rm -rf /snap /var/snap /var/lib/snapd /var/cache/snapd /root/snap
  rm -f /etc/systemd/system/cloud-final.service.wants/snapd.seeded.service   # cloud-final's want of it, if left
fi
"""
NO_UPDATES_DISTRO = {"debian": "", "ubuntu": NO_UPDATES_UBUNTU, "almalinux": "", "rocky": "", "alpine": ""}


KEEP_AUTO_UPDATES = "set -eu\necho 'automatic updates kept as the parent has them (keepAutoUpdates: true)'\n"

# The test instance of a recipe with keepAutoUpdates: true boots with apt's timers live, so apt-daily or
# apt-daily-upgrade (which runs unattended-upgrades) could hold the dpkg lock, or change packages, while the test
# phases and the CVE scan run. Its timers are stopped and masked, one at a time (a missing unit doesn't stop the
# rest): masked, not only stopped, so a component's `Reboot` step in its test phase doesn't start them again. Only in
# the test instance, a copy of the image already exported and thrown away afterwards: the image keeps them. A run
# already started or queued is waited for rather than stopped, since a stop mid-dpkg can leave packages
# half-configured; one still going after 15 minutes fails the test stage, as its tests would run beside it. A timer
# that can't be masked (a unit file of its own in /etc) is stopped only, said on stderr: it can't fire before a
# reboot. The same rule in every family's hold: one that would let the job run before a reboot fails. Without
# the flag the image has them masked already, so this step runs only with it.
TEST_HOLD_APT = """set -u
for u in apt-daily.timer apt-daily-upgrade.timer apt-listchanges.timer; do
  systemctl stop "$u" 2>/dev/null || true
  systemctl mask "$u" >/dev/null 2>&1 || echo "couldn't mask $u (a unit file of its own in /etc?): stopped only" >&2
done
waited=0
while :; do
  busy=
  for s in apt-daily.service apt-daily-upgrade.service; do
    state=$(systemctl show -p ActiveState --value "$s" 2>/dev/null || true)
    case "$state" in activating|active|deactivating|reloading) busy="$busy $s"; continue ;; esac
    if systemctl list-jobs --no-legend 2>/dev/null | grep -q " $s "; then busy="$busy $s"; fi
  done
  [ -z "$busy" ] && break
  if [ "$waited" -ge 900 ]; then
    echo "apt's own run still going after 15 minutes:$busy" >&2
    exit 1
  fi
  [ "$waited" -eq 0 ] && echo "waiting for apt's own run to finish:$busy"
  sleep 5
  waited=$((waited + 5))
done
echo "apt's timers stopped and masked in the test instance; the image keeps them"
"""


# ---- the rpm family: dnf and rpm (AlmaLinux, Rocky Linux) ------------------------------------------------------------
# What the deb family's pieces above do, for an rpm image: its version order, its security index, the seen check,
# the owned check, its package list, its no-updates step and its test hold. FAMILIES below names them.

RPM_PART = re.compile(r"[A-Za-z0-9._+~^]+")   # a version or a release: rpm refuses a '-' in either


def rpm_split(v):
    """(epoch, version, release) the way rpm reads `[epoch:]version-release`: the epoch ends at the first ':', the
    release starts after the last '-'. ValueError for an EVR rpm wouldn't take (no release, an empty part)."""
    epoch, _, rest = v.partition(":") if ":" in v else ("0", "", v)
    ver, _, rel = rest.rpartition("-")
    if not (re.fullmatch(r"[0-9]+", epoch) and RPM_PART.fullmatch(ver) and RPM_PART.fullmatch(rel)):
        raise ValueError(f"not an rpm version: {v!r}")
    return int(epoch), ver, rel


def _ascii_alpha(c):
    return "a" <= c <= "z" or "A" <= c <= "Z"


def _ascii_digit(c):
    return "0" <= c <= "9"


def rpmvercmp(a, b):
    """-1, 0 or 1 as rpm's rpmvercmp orders two versions (or two releases): alternating runs of digits (numerically)
    and letters (by byte), anything else a separator; ~ before everything, even the end; ^ after the end but before
    anything else; a run of digits newer than one of letters."""
    if a == b:
        return 0
    i = j = 0
    while i < len(a) or j < len(b):
        while i < len(a) and not (_ascii_alpha(a[i]) or _ascii_digit(a[i])) and a[i] not in "~^":
            i += 1
        while j < len(b) and not (_ascii_alpha(b[j]) or _ascii_digit(b[j])) and b[j] not in "~^":
            j += 1
        ca, cb = a[i:i + 1], b[j:j + 1]   # "" at the end
        if ca == "~" or cb == "~":
            if ca != "~":
                return 1
            if cb != "~":
                return -1
            i += 1
            j += 1
            continue
        if ca == "^" or cb == "^":
            if not ca:
                return -1
            if not cb:
                return 1
            if ca != "^":
                return 1
            if cb != "^":
                return -1
            i += 1
            j += 1
            continue
        if not (ca and cb):
            break
        kind = _ascii_digit if _ascii_digit(ca) else _ascii_alpha
        si, sj = i, j
        while i < len(a) and kind(a[i]):
            i += 1
        while j < len(b) and kind(b[j]):
            j += 1
        sa, sb = a[si:i], b[sj:j]
        if not sb:   # the other run is of the other kind: digits are newer than letters
            return 1 if kind is _ascii_digit else -1
        if kind is _ascii_digit:
            sa, sb = sa.lstrip("0"), sb.lstrip("0")
            if len(sa) != len(sb):
                return -1 if len(sa) < len(sb) else 1
        if sa != sb:
            return -1 if sa < sb else 1
    if i >= len(a) and j >= len(b):
        return 0
    return -1 if i >= len(a) else 1


def rpm_cmp(a, b):
    """-1, 0 or 1 as rpm orders two EVRs (`rpmdev-vercmp a b`): the epoch (none is 0), then the version, then the
    release, each by rpmvercmp. ValueError for one rpm wouldn't take."""
    ea, va, ra = rpm_split(a)
    eb, vb, rb = rpm_split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    return rpmvercmp(va, vb) or rpmvercmp(ra, rb)


def rpm_evr(epoch, version, release):
    """An EVR as the package list writes it (RPM_PACKAGE_LIST) and dnf prints it: no epoch when it's 0 or none."""
    return (f"{epoch}:" if epoch not in (None, "", "0") else "") + f"{version}-{release}"


UPDATEINFO_MAX = 256 << 20   # bytes one repository's updateinfo may decompress to (AlmaLinux 10's AppStream: 6 MB)
REPO_NS = "{http://linux.duke.edu/metadata/repo}"


def repomd_updateinfo(data):
    """(location, sha256) of the updateinfo a repository's repomd.xml (<data>, bytes) names. ValueError when it names
    none, or one that isn't a plain file in repodata/ with a sha256, so the url built from it stays in the
    repository."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"repomd.xml doesn't parse ({e})") from None
    for d in root.iter(REPO_NS + "data"):
        if d.get("type") != "updateinfo":
            continue
        loc = d.find(REPO_NS + "location")
        sums = d.find(REPO_NS + "checksum")
        href = loc.get("href") if loc is not None else None
        sha = (sums.text or "").strip() if sums is not None and sums.get("type") == "sha256" else ""
        if not (href and re.fullmatch(r"repodata/[A-Za-z0-9_.-]+\.xml\.(gz|xz)", href)):
            raise ValueError(f"repomd.xml's updateinfo isn't a file in repodata/: {href!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("repomd.xml's updateinfo has no sha256")
        return href, sha
    raise ValueError("repomd.xml names no updateinfo")


def parse_updateinfo(text, name="security index"):
    """{package: newest fixed EVR} from an updateinfo (<text>, bytes): every package of its security advisories, any
    architecture but source (<name>, for the log). An EVR rpm wouldn't take is skipped with a line."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"updateinfo doesn't parse ({e})") from None
    out = {}
    for u in root.iter("update"):
        if u.get("type") != "security":
            continue
        for pkg in u.iter("package"):
            p, arch = pkg.get("name"), pkg.get("arch")
            if not p or arch == "src" or not (pkg.get("version") and pkg.get("release")):
                continue
            v = rpm_evr(pkg.get("epoch"), pkg.get("version"), pkg.get("release"))
            try:
                if p not in out and rpm_split(v) or p in out and rpm_cmp(v, out[p]) > 0:
                    out[p] = v
            except ValueError:   # one package rpm wouldn't take: the rest of the index still counts
                print(f"{config.LOG_PREFIX}: {name}: {p} {v!r} isn't an rpm version; skipped", file=sys.stderr)
    return out


def rpm_index(data, name, url):
    """{package: newest fixed EVR} from one repository: <data> its repomd.xml as fetched from <url>, whose updateinfo
    (fetched beside it) must match the sha256 repomd.xml gives it, or ValueError. <name>, for the log."""
    href, sha = repomd_updateinfo(data)
    base = url.rsplit("/repodata/", 1)[0]
    blob = upstream.fetch_raw(f"{base}/{href}")
    if hashlib.sha256(blob).hexdigest() != sha:
        raise ValueError(f"{base}/{href} isn't the file repomd.xml names (sha256 differs)")
    if href.endswith(".gz"):
        text = gunzip_capped(blob, UPDATEINFO_MAX)
    else:
        import lzma
        d = lzma.LZMADecompressor()
        text = d.decompress(blob, UPDATEINFO_MAX + 1)
        if len(text) > UPDATEINFO_MAX or not d.eof:
            raise ValueError(f"{href}: over {UPDATEINFO_MAX} bytes decompressed, or cut short")
    return parse_updateinfo(text, name)


RPM_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")   # what an rpm package name may hold, never a leading -


def dnf_seen(b, pkgs, index, log):
    """apt_seen for the rpm family: {pkg: {EVRs}} the build instance's own dnf offers for each package whose security
    fix the image still lacks (`dnf repoquery`, after the upgrade and before the seal; every version its enabled
    repositories hold). {} when nothing is lacking; None when dnf couldn't be asked. A name that fails RPM_NAME isn't
    asked and counts as seen, so as tried."""
    if not index:
        return None
    lacking = fix_set(security_fixes({"packages": pkgs}, index, family="rpm"))
    names = sorted(p for p in lacking if RPM_NAME.fullmatch(p))
    odd = {p: lacking[p] for p in lacking if p not in names}
    if odd:
        log.line(f"build: {', '.join(sorted(odd))}: not an rpm package name; not asked of dnf, counted as tried")
    if not names:
        return {p: {v} for p, v in odd.items()}
    code, out, err = b.exec("set -e\ndnf -q repoquery --qf '%{name} %{evr}' " + " ".join(names) + "\n", 300)
    if code != 0 or instance.stdout_cut(b):
        why = common.tail(err or out, 2) if code != 0 else "its output cut by the guest agent"
        log.line(f"build: dnf repoquery failed ({why}); the fixes the image lacks count as tried")
        return None
    seen = {p: {v} for p, v in odd.items()}
    for line in (out or "").splitlines():   # "openssl-libs 1:3.5.1-4.el10_1"
        parts = line.split()
        if len(parts) == 2 and parts[0] in names:
            seen.setdefault(parts[0], set()).add(parts[1].removeprefix("0:"))
    missed = [f"{p} {v}" for p, v in lacking.items() if p in names and v not in seen.get(p, ())]
    if missed:
        log.line(f"build: dnf here doesn't offer {', '.join(missed)} yet (a mirror behind the security index): "
                 f"not recorded as tried, so the next run builds for it")
    return seen


# OWNED_CHECK for the rpm family, with its exit codes. rpm -qf can't search under a directory (dpkg -S's `*`), and
# exits 1 alike for "not owned" and for a database it can't read, so instead every file and directory every package
# lists is read once (rpm -qa, each "<package>: <path>"), and any that is the directory or under it is an owner.
# A database that can't be read fails rpm -qa: exit 4. No rpm here: exit 3.
OWNED_CHECK_RPM = """set -u
command -v rpm >/dev/null || { echo "no rpm in the image" >&2; exit 3; }
dir=@DIR@
files=$(rpm -qa --qf '[%{=NAME}: %{FILENAMES}\\n]') || exit 4
owned=$(printf '%s\\n' "$files" | D="$dir" awk '{
  i = index($0, ": "); f = substr($0, i + 2)
  if (i > 0 && (f == ENVIRON["D"] || index(f, ENVIRON["D"] "/") == 1)) print }' | head -n 3)
if [ -n "$owned" ]; then printf '%s\\n' "$owned"; exit 5; fi
if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then exit 6; fi
mkdir -p "$dir" && chown 0:0 "$dir" && chmod 00755 "$dir" || exit 7
exit 0
"""

# The image's packages, "name EVR" per line (rpm_evr's form: no epoch when it's none), sorted, so two builds' lists
# compare line by line. Every installed package: rpm has no config-files state. An installonly package (the kernel)
# can be in it at two versions; the newest is the one a fix is matched against (security_fixes). The gpg-pubkey
# entries (the keys rpm trusts) are listed too, as rpm lists them.
RPM_PACKAGE_LIST = ("set -o pipefail\n"
                    "rpm -qa --qf '%{NAME} %|EPOCH?{%{EPOCH}:}:{}|%{VERSION}-%{RELEASE}\\n' | LC_ALL=C sort\n")

# NO_UPDATES for the rpm family: dnf-automatic's timers (the package isn't in AlmaLinux's cloud image as published,
# but a component may install it) and dnf-makecache's, which fetches metadata on its own, each disabled and masked
# one at a time (a missing unit is masked too, so a later install stays off), with their services, as apt's are;
# PackageKit's offline update, which applies a prepared update at a reboot, is masked the same way.
DNF_TIMERS = ("dnf-makecache.timer dnf-automatic.timer dnf-automatic-download.timer dnf-automatic-install.timer "
              "dnf-automatic-notifyonly.timer")
NO_UPDATES_DNF = f"""set -eu
for u in {DNF_TIMERS}; do
  systemctl disable --now "$u" 2>/dev/null || true
  systemctl mask "$u"
  rm -f /etc/systemd/system/*.wants/"$u"
done
systemctl mask dnf-makecache.service dnf-automatic.service dnf-automatic-download.service \\
  dnf-automatic-install.service dnf-automatic-notifyonly.service packagekit-offline-update.service
"""
# TEST_HOLD_APT for the rpm family: dnf's timers stopped and masked in the test instance of a keepAutoUpdates
# recipe, and a run already going waited for (15 minutes at most), as apt's.
TEST_HOLD_DNF = f"""set -u
for u in {DNF_TIMERS}; do
  systemctl stop "$u" 2>/dev/null || true
  systemctl mask "$u" >/dev/null 2>&1 || echo "couldn't mask $u (a unit file of its own in /etc?): stopped only" >&2
done
waited=0
while :; do
  busy=
  for s in dnf-makecache.service dnf-automatic.service dnf-automatic-download.service dnf-automatic-install.service \\
      dnf-automatic-notifyonly.service; do
    state=$(systemctl show -p ActiveState --value "$s" 2>/dev/null || true)
    case "$state" in activating|active|deactivating|reloading) busy="$busy $s"; continue ;; esac
    if systemctl list-jobs --no-legend 2>/dev/null | grep -q " $s "; then busy="$busy $s"; fi
  done
  [ -z "$busy" ] && break
  if [ "$waited" -ge 900 ]; then
    echo "dnf's own run still going after 15 minutes:$busy" >&2
    exit 1
  fi
  [ "$waited" -eq 0 ] && echo "waiting for dnf's own run to finish:$busy"
  sleep 5
  waited=$((waited + 5))
done
echo "dnf's timers stopped and masked in the test instance; the image keeps them"
"""


# ---- the apk family: apk-tools and OpenRC (Alpine) -----------------------------------------------------------------
# What the deb and rpm families' pieces do, for an Alpine image: apk's version order, Alpine's security database
# (secdb) as the security index, the seen check, the owned check, the package list, the no-updates step and the test
# hold. FAMILIES below names them, with instance's APK_BOOTSTRAP, UPGRADE_APK, KERNEL_BOOTS_APK and seals. Facts from
# apk-tools 3.0.12 (Alpine 3.24's and 3.25's, aports main/apk-tools, checked 2026-12-17) unless said otherwise.

# apk's version order, ported from apk-tools' src/version.c (3.0.12): `digit{.digit}...{letter}{_suf{#}}...{~hash}
# {-r#}`. The first number and each later one compare as numbers, unless either of a pair after the first starts with
# 0 (then as strings, Gentoo's rule); one lowercase letter after the numbers; suffixes in the order alpha, beta, pre,
# rc, (none), cvs, svn, git, hg, p, each with an optional number; a commit hash (lowercase hex) compared as a string;
# the revision (-r#) as a number. Two versions equal up to where one ends: the longer is newer, unless what it has next
# is a pre-release suffix (alpha to rc). Anything else makes a version invalid (apk version -c); apk still orders an
# invalid one by the same walk, and so does apk_vercmp. A number over 64 bits is invalid, as apk's parse fails on
# overflow.
# Checked against every line of apk-tools 3.0.12's own version table (test/unit/version.data), 2026-12-17.
APK_SUFFIXES = {"alpha": 0, "beta": 1, "pre": 2, "rc": 3, "cvs": 5, "svn": 6, "git": 7, "hg": 8, "p": 9}
APK_SUFFIX_NONE = 4   # where no suffix sits in that order: before cvs, after rc
_T_INITIAL, _T_DIGIT, _T_LETTER, _T_SUFFIX, _T_SUFFIX_NO, _T_HASH, _T_REVISION, _T_END, _T_INVALID = range(9)
_UINT64 = (1 << 64) - 1


def _apk_tokens(v):
    """(kind, text) for each part of apk version <v>, as version.c's token_first and token_next read it, ending with
    (_T_END, None) or, where it stops making sense, (_T_INVALID, None)."""
    def digits(i):
        j = i
        while j < len(v) and "0" <= v[j] <= "9":
            j += 1
        return j, (v[i:j] if i < j and int(v[i:j]) <= _UINT64 else None)
    i, val = digits(0)
    if val is None:
        yield _T_INVALID, None
        return
    tok = _T_INITIAL
    yield tok, val
    while i < len(v):
        c = v[i]
        if "a" <= c <= "z":
            if tok > _T_DIGIT:
                break
            tok, val, i = _T_LETTER, c, i + 1
        elif c == "." or "0" <= c <= "9":
            if c == ".":
                if tok > _T_DIGIT:
                    break
                i += 1
            if tok in (_T_INITIAL, _T_DIGIT):
                tok = _T_DIGIT
            elif tok == _T_SUFFIX:
                tok = _T_SUFFIX_NO
            else:
                break
            i, val = digits(i)
            if val is None:
                break
        elif c == "_":
            if tok > _T_SUFFIX_NO:
                break
            j = i + 1
            while j < len(v) and "a" <= v[j] <= "z":
                j += 1
            if v[i + 1:j] not in APK_SUFFIXES:
                break
            tok, val, i = _T_SUFFIX, v[i + 1:j], j
        elif c == "~":
            if tok >= _T_HASH:
                break
            j = i + 1
            while j < len(v) and v[j] in "0123456789abcdef":
                j += 1
            if j == i + 1:
                break
            tok, val, i = _T_HASH, v[i + 1:j], j
        elif c == "-":
            if tok >= _T_REVISION or v[i:i + 2] != "-r":
                break
            tok = _T_REVISION
            i, val = digits(i + 2)
            if val is None:
                break
        else:
            break
        yield tok, val
    else:
        yield _T_END, None
        return
    yield _T_INVALID, None


def apk_valid(v):
    """Whether apk takes <v> as a version (`apk version -c`)."""
    return all(t != _T_INVALID for t, _ in _apk_tokens(v))


def _apk_token_cmp(kind, a, b):
    if kind == _T_HASH or kind == _T_DIGIT and (a[0] == "0" or b[0] == "0"):
        a, b = a.encode(), b.encode()   # apk_blob_sort: bytes, then the shorter first
    elif kind == _T_SUFFIX:
        a, b = APK_SUFFIXES[a], APK_SUFFIXES[b]
    elif kind != _T_LETTER:
        a, b = int(a), int(b)
    return (a > b) - (a < b)


def apk_vercmp(a, b):
    """-1, 0 or 1 as apk orders two versions (`apk version -t a b`), valid or not (apk_version_compare)."""
    ta, tb = _apk_tokens(a), _apk_tokens(b)
    while True:
        (ka, va), (kb, vb) = next(ta), next(tb)
        if ka != kb or ka >= _T_END:
            break
        r = _apk_token_cmp(ka, va, vb)
        if r:
            return r
    if ka == kb:
        return 0
    if ka == _T_SUFFIX and APK_SUFFIXES[va] < APK_SUFFIX_NONE:
        return -1
    if kb == _T_SUFFIX and APK_SUFFIXES[vb] < APK_SUFFIX_NONE:
        return 1
    return -1 if ka > kb else 1


def apk_cmp(a, b):
    """-1, 0 or 1 as apk orders two package versions; ValueError for one apk wouldn't take (apk_valid)."""
    for v in (a, b):
        if not apk_valid(v):
            raise ValueError(f"not an apk version: {v!r}")
    return apk_vercmp(a, b)


# Alpine's security database, one JSON file per release and repository (https://secdb.alpinelinux.org/<release>/
# <main|community>.json; checked 2026-12-17, v3.24's and v3.25's): `packages`, each {"pkg": {"name": <origin>,
# "secfixes": {<version>: [<CVE-… and other ids>]}}}, plus the release (`distroversion`) and repository (`reponame`)
# it's for. No severity, and no signature or checksum: HTTPS alone, as Debian's checksums. Keyed by the origin (the
# aport, the source package), never by each binary package an image lists: openssl's fixes are libcrypto3's and
# libssl3's too, at the same version, as every binary package an aport builds has its version. So each repository's
# APKINDEX (its binary packages, each with its origin, `P:` and `o:`) is read beside it, from Alpine's mirror at the
# release and repository the secdb file's own url names (checked against the file's distroversion and reponame), for
# amd64 (x86_64: the nodes'), and every binary package of an origin with fixes gets that origin's newest fixed version.
# A version of "0" lists CVEs that never applied to the release's package (inferred from the data, 2026-12-17:
# openssl's "0" lists CVEs fixed long before the release), so it's no fix. The APKINDEX's signature is checked before
# anything in it is read (apkindex_signed), against Alpine's keys pinned in APK_KEYS, as apk itself checks it.
SECDB_URL = re.compile(r"https://secdb\.alpinelinux\.org/(v[0-9]+\.[0-9]+)/(main|community)\.json")
APKINDEX_URL = "https://dl-cdn.alpinelinux.org/alpine/{release}/{repo}/x86_64/APKINDEX.tar.gz"
APKINDEX_MAX = 64 << 20   # bytes one APKINDEX may decompress to (v3.24 main's: 2.4 MB, checked 2026-12-17)

# An APKINDEX.tar.gz is two gzip members (apk-tools 3.0.12's src/extract_v2.c, and Alpine's own v3.24 and v3.25 main
# and community indexes, checked 2026-12-18): the first a tar holding only signatures, each `.SIGN.<type>.<key name>`,
# an RSA PKCS#1 v1.5 signature by the key of that name over the raw bytes of everything after the first member (the
# index's gzip member as served, not its decompressed tar), the type giving the digest: RSA SHA-1 (what Alpine signs
# with today), RSA256 SHA-256, RSA512 SHA-512. apk takes the first signature by a key it trusts (/etc/apk/keys), refuses
# the index when that one doesn't verify or none is by a trusted key, and skips a signature over 64 KiB; DSA, which apk
# still reads, has no Alpine key and is skipped here. The trusted keys are the ones alpine-keys installs for x86_64:
# APK_KEYS pins each by name to the sha256 of its DER form, shipped in lib/pvebakery/keys/ (parentdefs.KEYS), as
# the parents' signing keys are. Taken 2026-12-18 from aports main/alpine-keys (pkgver 2.6, APKBUILD's x86_64 lines;
# each file matched the APKBUILD's sha512sums and https://alpinelinux.org/keys/'s copy), the PEM's base64 body decoded;
# 6165ee59 signs v3.24's and v3.25's indexes (checked 2026-12-18). A key Alpine adds later is refused until it's
# pinned here.
APK_KEYS = {
    "alpine-devel@lists.alpinelinux.org-4a6a0840.rsa.pub":
        ("alpine-apk-4a6a0840.der", "4e0c26751a474db486b0a8f37e37ff02e12465e8cea8ef08614ac173cb870f28"),
    "alpine-devel@lists.alpinelinux.org-5261cecb.rsa.pub":
        ("alpine-apk-5261cecb.der", "bb1f0937c138e81a838e0958c4c756547dac85794e38bf1a5536a0808dcf95f2"),
    "alpine-devel@lists.alpinelinux.org-6165ee59.rsa.pub":
        ("alpine-apk-6165ee59.der", "8a70fc55f1a6fb2a392ad5a3e71aff82a637b2b33659c046f6b6a909bb5d1ab7"),
}
APK_SIG_TYPES = {"RSA": "sha1", "RSA256": "sha256", "RSA512": "sha512"}
APK_SIG_MAX = 1 << 20   # bytes the signatures' member may decompress to (Alpine's: one 512-byte signature, 1.5 KB)
# The DER DigestInfo before each digest in an RSA PKCS#1 v1.5 signature (RFC 8017, section 9.2, note 1)
DIGEST_INFO = {"sha1": bytes.fromhex("3021300906052b0e03021a05000414"),
               "sha256": bytes.fromhex("3031300d060960864801650304020105000420"),
               "sha512": bytes.fromhex("3051300d060960864801650304020305000440")}
RSA_ALGORITHM = bytes.fromhex("06092a864886f70d0101010500")   # rsaEncryption's OID, then NULL parameters


def _der(data, i, tag):
    """(start, end) of the contents of the DER element at data[i], which must have <tag>; ValueError otherwise."""
    if i + 2 > len(data) or data[i] != tag:
        raise ValueError("not the DER element expected")
    n, i = data[i + 1], i + 2
    if n & 0x80:
        k = n & 0x7F
        if not 1 <= k <= 4 or i + k > len(data):
            raise ValueError("a DER length that isn't one")
        n, i = int.from_bytes(data[i:i + k], "big"), i + k
    if i + n > len(data):
        raise ValueError("a DER element cut short")
    return i, i + n


def rsa_public_key(der):
    """(n, e) of the RSA public key in <der>, a DER SubjectPublicKeyInfo (an .rsa.pub's PEM body, decoded); ValueError
    for anything else."""
    s, end = _der(der, 0, 0x30)
    a, b = _der(der, s, 0x30)   # AlgorithmIdentifier
    bs, be = _der(der, b, 0x03)   # the key, a BIT STRING
    if end != len(der) or der[a:b] != RSA_ALGORITHM or be != end or der[bs:bs + 1] != b"\x00":
        raise ValueError("not an RSA public key")
    ks, ke = _der(der, bs + 1, 0x30)   # RSAPublicKey: modulus, publicExponent
    ns, ne = _der(der, ks, 0x02)
    es, ee = _der(der, ne, 0x02)
    if ke != be or ee != ke:
        raise ValueError("not an RSA public key")
    n, e = int.from_bytes(der[ns:ne], "big"), int.from_bytes(der[es:ee], "big")
    if n < 1 << 1023 or e < 3 or e % 2 == 0:
        raise ValueError("an RSA public key under 1024 bits or with an even or too small exponent")
    return n, e


def rsa_verify(key, digest, sig, data):
    """Whether <sig> is an RSA PKCS#1 v1.5 signature by <key> ((n, e)) over <data> with <digest> (DIGEST_INFO's): the
    signature's whole encoded message rebuilt and compared (RFC 8017, section 8.2.2), never parsed."""
    n, e = key
    k = (n.bit_length() + 7) // 8
    t = DIGEST_INFO[digest] + hashlib.new(digest, data).digest()
    if len(sig) != k or k < len(t) + 11:
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t)


def apk_key(name):
    """(n, e) of the pinned Alpine key <name> (APK_KEYS); None for a key that isn't pinned. ValueError when its shipped
    file is missing or isn't the pinned one."""
    if name not in APK_KEYS:
        return None
    file, sha256 = APK_KEYS[name]
    try:
        with open(os.path.join(parentdefs.KEYS, file), "rb") as f:
            der = f.read(64 << 10)
    except OSError as e:
        raise ValueError(f"Alpine's key {name} can't be read ({e})") from None
    if hashlib.sha256(der).hexdigest() != sha256:
        raise ValueError(f"Alpine's key {name}: {file} isn't the pinned key (sha256 {sha256})")
    return rsa_public_key(der)


def apkindex_signed(data):
    """The signed part of one APKINDEX.tar.gz (<data>, its bytes): every byte after its first gzip member, once a
    signature in that member by one of Alpine's pinned keys (APK_KEYS) verifies over them, as apk checks it.
    ValueError when the first member isn't a tar of signatures alone, no signature is by a pinned key, or the first
    one that is doesn't verify."""
    import tarfile
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        head = d.decompress(data, APK_SIG_MAX + 1)
    except zlib.error as e:
        raise ValueError(f"the APKINDEX's signatures aren't a whole gzip stream ({e})") from None
    if not d.eof:
        raise ValueError(f"the APKINDEX's signatures are cut short or over {APK_SIG_MAX} bytes")
    body = d.unused_data
    if not body:
        raise ValueError("an APKINDEX with nothing after its signatures")
    sigs = []
    try:
        with tarfile.open(fileobj=io.BytesIO(head), mode="r:") if head else contextlib.nullcontext(()) as t:
            for m in t:
                parts = m.name.split(".", 3)   # "", "SIGN", type, key name
                if not (m.isfile() and len(parts) == 4 and parts[:2] == ["", "SIGN"] and "/" not in m.name):
                    raise ValueError(f"the APKINDEX's signature member holds {m.name!r}, not a signature")
                if m.size <= 65536:   # apk skips a bigger one
                    sigs.append((parts[2], parts[3], t.extractfile(m).read()))
    except tarfile.TarError as e:
        raise ValueError(f"the APKINDEX's signatures aren't a tar ({e})") from None
    for kind, name, sig in sigs:
        key = apk_key(name) if kind in APK_SIG_TYPES else None
        if key is None:
            continue
        if not rsa_verify(key, APK_SIG_TYPES[kind], sig, body):
            raise ValueError(f"the APKINDEX's signature by {name} doesn't verify")
        return body
    found = ", ".join(f".SIGN.{k}.{n}" for k, n, _ in sigs) or "none"
    raise ValueError(f"the APKINDEX has no RSA signature by a pinned Alpine key (signatures: {found})")


def secdb_entries(data):
    """(release, repository, [(origin, {version: [ids]})]) from one secdb file (<data>, its JSON bytes), every entry
    as the file has it. ValueError when it isn't secdb's format."""
    try:
        d = json.loads(data)
    except ValueError as e:
        raise ValueError(f"secdb doesn't parse ({e})") from None
    secdb = (isinstance(d, dict) and isinstance(d.get("packages"), list) and isinstance(d.get("distroversion"), str)
             and isinstance(d.get("reponame"), str))
    if not secdb:   # a format change: never read as "no fixes"
        raise ValueError("not a secdb file (no packages, distroversion or reponame)")
    out = []
    for e in d["packages"]:
        pkg = e.get("pkg") if isinstance(e, dict) else None
        entry = isinstance(pkg, dict) and isinstance(pkg.get("name"), str) and isinstance(pkg.get("secfixes"), dict)
        if not entry:
            raise ValueError(f"a secdb entry that isn't a package's: {str(e)[:100]!r}")
        out.append((pkg["name"], pkg["secfixes"]))
    return d["distroversion"], d["reponame"], out


def parse_secdb(data, name="security index"):
    """(release, repository, {origin: newest fixed version}) from one secdb file (<data>, its JSON bytes; <name>, for
    the log). A "0" isn't a fix; a version apk wouldn't take is skipped with a line. ValueError when it isn't secdb's
    format."""
    release, repo, entries = secdb_entries(data)
    out = {}
    for p, secfixes in entries:
        for v in secfixes:
            if v == "0":
                continue
            if not apk_valid(v):   # one version apk wouldn't take: the rest of the index still counts
                print(f"{config.LOG_PREFIX}: {name}: {p} {v!r} isn't an apk version; skipped", file=sys.stderr)
                continue
            if p not in out or apk_vercmp(v, out[p]) > 0:
                out[p] = v
    return release, repo, out


def gunzip_members(data, limit):
    """Every gzip member of <data> one after another (an APKINDEX.tar.gz is two: the signature's, then the index's),
    refusing (ValueError) output over <limit> bytes or a member cut short."""
    out = bytearray()
    while data:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out += d.decompress(data, limit + 1 - len(out))
        except zlib.error as e:
            raise ValueError(f"not a whole gzip stream ({e})") from None
        if len(out) > limit or d.unconsumed_tail:
            raise ValueError(f"over {limit} bytes decompressed")
        if not d.eof:
            raise ValueError("the gzip stream is cut short")
        data = d.unused_data
    return bytes(out)


def parse_apkindex(data):
    """{binary package: its origin} from one APKINDEX.tar.gz (<data>, its bytes), its signature checked first
    (apkindex_signed) and only the signed part read: the APKINDEX file's `P:` and `o:` lines (a package with no origin
    is its own). ValueError when the signature doesn't check out, there's no APKINDEX in it, or it names no package."""
    import tarfile
    body = apkindex_signed(data)
    try:
        with tarfile.open(fileobj=io.BytesIO(gunzip_members(body, APKINDEX_MAX))) as t:
            m = t.getmember("APKINDEX")
            f = t.extractfile(m) if m.isfile() else None
            text = f.read().decode("utf-8", "replace") if f else ""
    except (tarfile.TarError, KeyError) as e:
        raise ValueError(f"no APKINDEX in the archive ({e})") from None
    out = {}
    for rec in text.split("\n\n"):
        f = dict(x.split(":", 1) for x in rec.split("\n") if len(x) > 2 and x[1] == ":")
        if f.get("P"):
            out[f["P"]] = f.get("o") or f["P"]
    if not out:
        raise ValueError("an APKINDEX that names no package")
    return out


def apk_index(data, name, url):
    """{binary package: newest fixed version} from one secdb file: <data> as fetched from <url> (SECDB_URL's form),
    each origin's fix given to every binary package the release's APKINDEX for that repository names with that origin
    (fetched here). ValueError when <url> isn't a secdb file's, or the file is another release's or repository's."""
    m = SECDB_URL.fullmatch(url)
    if not m:
        raise ValueError(f"{url} isn't a secdb file's url")
    release, repo, fixes = parse_secdb(data, name)
    if (release, repo) != m.groups():
        raise ValueError(f"{url} holds {release} {repo}'s fixes")
    origins = parse_apkindex(upstream.fetch_raw(APKINDEX_URL.format(release=release, repo=repo)))
    return {p: fixes[o] for p, o in origins.items() if o in fixes}


APK_NAME = re.compile(r"[A-Za-z0-9_+][A-Za-z0-9_.+-]*")   # what an apk package name may hold (ctype.c), no leading -


def apk_seen(b, pkgs, index, log):
    """apt_seen for the apk family: {pkg: {versions}} the build instance's own apk offers for each package whose
    security fix the image still lacks (`apk policy`, after the upgrade and before the seal empties its indexes: every
    version its repositories hold, and the installed one). {} when nothing is lacking; None when apk couldn't be asked.
    A name that fails APK_NAME isn't asked and counts as seen, so as tried."""
    if not index:
        return None
    lacking = fix_set(security_fixes({"packages": pkgs}, index, family="apk"))
    names = sorted(p for p in lacking if APK_NAME.fullmatch(p))
    odd = {p: lacking[p] for p in lacking if p not in names}
    if odd:
        log.line(f"build: {', '.join(sorted(odd))}: not an apk package name; not asked of apk, counted as tried")
    if not names:
        return {p: {v} for p, v in odd.items()}
    code, out, err = b.exec("set -e\napk policy " + " ".join(names) + "\n", 120)
    if code != 0 or instance.stdout_cut(b):
        why = common.tail(err or out, 2) if code != 0 else "its output cut by the guest agent"
        log.line(f"build: apk policy failed ({why}); the fixes the image lacks count as tried")
        return None
    seen = {p: {v} for p, v in odd.items()}
    cur = None
    # app_policy.c's lines: "<name> policy:", then "  <version>:" for each version, each followed by "    <where>"
    for line in (out or "").splitlines():
        if line.endswith(" policy:") and not line.startswith(" "):
            cur = line[:-len(" policy:")]
        elif cur in names and line.startswith("  ") and not line.startswith("   ") and line.endswith(":"):
            seen.setdefault(cur, set()).add(line.strip()[:-1])
    missed = [f"{p} {v}" for p, v in lacking.items() if p in names and v not in seen.get(p, ())]
    if missed:
        log.line(f"build: apk here doesn't offer {', '.join(missed)} yet (a mirror behind the security index): "
                 f"not recorded as tried, so the next run builds for it")
    return seen


# OWNED_CHECK for the apk family, with its exit codes. `apk info --who-owns` takes a file or a directory, but can't
# search under a directory, and exits with the count of paths it found no owner for, alike for "not owned" and a
# database it can't read (app_info.c's info_who_owns, and apk-tools' own query test). So, as rpm's, every directory
# and file every installed package owns is read once, from apk's installed database, /lib/apk/db/installed (each
# package's `P:` name, its `F:` directories and the `R:` files in the directory before them, paths relative to /:
# database.c's apk_db_fdb_write), and any that is the directory or under it is an owner. A database that's missing or
# names no package: exit 4. No apk here: exit 3.
OWNED_CHECK_APK = """set -u
command -v apk >/dev/null || { echo "no apk in the image" >&2; exit 3; }
dir=@DIR@
db=/lib/apk/db/installed
grep -q '^P:' "$db" 2>/dev/null || { echo "$db unreadable or names no package" >&2; exit 4; }
# readable and naming packages (above), so awk failing on it is all but ruled out; as OWNED_CHECK_RPM, an awk that
# did fail would leave "owned" empty: unowned
owned=$(D="${dir#/}" awk '
  /^P:/ { p = substr($0, 3); f = "" }
  /^F:/ { f = substr($0, 3); x = f }
  /^R:/ { x = (f == "" ? "" : f "/") substr($0, 3) }
  /^[FR]:/ { if (x == ENVIRON["D"] || index(x, ENVIRON["D"] "/") == 1) print p ": /" x }' "$db" | head -n 3)
if [ -n "$owned" ]; then printf '%s\\n' "$owned"; exit 5; fi
if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then exit 6; fi
mkdir -p "$dir" && chown 0:0 "$dir" && chmod 00755 "$dir" || exit 7
exit 0
"""

# The image's packages, "name version" per line, sorted, from the same installed database (`P:` then `V:` in each
# package's record, apk_pkg_write_index_header). Every installed package: apk has no config-files state and keeps one
# version of each.
APK_PACKAGE_LIST = ("set -o pipefail\n"
                    "awk '/^P:/ { p = substr($0, 3) } /^V:/ { print p \" \" substr($0, 3) }' /lib/apk/db/installed |"
                    " LC_ALL=C sort\n")

# NO_UPDATES for the apk family: Alpine updates nothing by itself unless apk-cron is installed (main/apk-cron: a daily
# `apk upgrade` from /etc/periodic/daily/apk, which BusyBox's crond runs through run-parts; aports 3.24-stable,
# checked 2026-12-17; apk-autoupdate is only in edge's testing): removed, as apt's unattended-upgrades is purged.
NO_UPDATES_APK = """set -eu
if apk info -e apk-cron >/dev/null 2>&1; then
  apk --wait 600 del apk-cron
fi
"""
# TEST_HOLD_APT for the apk family: apk-cron's daily job (and any other periodic job named apk) made not executable
# in the test instance of a keepAutoUpdates recipe, so run-parts skips it (BusyBox 1.37.0's run-parts runs only
# executable files, checked 2026-12-17), and a run already going waited for (15 minutes at most), as apt's. A chmod
# that fails leaves the job to run at the next periodic tick, so it fails the step, as apt's rule says.
TEST_HOLD_APK = """set -u
for f in /etc/periodic/*/apk; do
  if [ -f "$f" ]; then
    if ! chmod a-x "$f"; then
      echo "couldn't hold $f: still executable, so run-parts would run it" >&2
      exit 1
    fi
    echo "$f held: not executable, so run-parts skips it"
  fi
done
waited=0
while pidof apk >/dev/null 2>&1; do
  if [ "$waited" -ge 900 ]; then
    echo "apk's own run still going after 15 minutes" >&2
    exit 1
  fi
  [ "$waited" -eq 0 ] && echo "waiting for apk's own run to finish"
  sleep 5
  waited=$((waited + 5))
done
echo "apk's periodic job held in the test instance; the image keeps it"
"""


def no_updates(parent, recipe):
    """The build's no-updates step for <recipe> (its document) on built-in parent <parent>: its family's (FAMILIES;
    deb's is NO_UPDATES), then what its distribution adds (NO_UPDATES_DISTRO; nothing for one not there), then the
    snapd purge for a parent whose images ship snapd, unless the recipe keeps it. A Debian parent's is NO_UPDATES
    alone. A recipe with keepAutoUpdates: true keeps the parent's own updates
    (unattended-upgrades, apt's timers and, on Ubuntu, its fetchers and release prompt): its step only says so, then
    purges snapd as above."""
    p = parentdefs.BUILTIN[parent]
    purge = PURGE_SNAPD if p.snapd and not recipe.get("keepSnapd") else ""
    if recipe.get("keepAutoUpdates"):
        return KEEP_AUTO_UPDATES + purge
    return FAMILIES[p.family].no_updates + NO_UPDATES_DISTRO.get(p.distro, "") + purge


@dataclass(frozen=True)
class Family:
    """One package family's profile: what a build runs and reads that depends on the package manager, not on the
    distribution (that's parentdefs.Parent.distro, and the tables keyed by it here). A parent, its security index and
    its CVE scanner each name one (parentdefs): deb (apt and dpkg: Debian, Ubuntu), rpm (dnf and rpm: AlmaLinux,
    Rocky Linux) and apk (apk-tools, with OpenRC and BusyBox: Alpine).
    Still deb-only outside it, and run only where they apply: the snapd purge (PURGE_SNAPD, for a parent with snapd), a
    container's ssl-cert purge and snakeoil strip (purge_ssl_cert, strip_snakeoil: each exits 0 with no dpkg-query
    answer, as on an rpm or apk image), and the build log's step names (build-upgrade, test-hold-apt).

    name           its key: parentdefs' `family`
    upgrade        the build instance's first step, the parent's packages brought up to date (its log: build-upgrade)
    upgrade_what   how a failed upgrade is named in the build's failure ("apt full-upgrade")
    kernel_boots   a VM's check, after the upgrade, that it runs the kernel the image boots: exit 0 it does, 10 it
                   doesn't (the build restarts it); "" for none
    old_kernels    a VM's removal of the kernels it no longer boots, after kernel_boots (and the restart); "" for none
                   (apk: one version of a package, so the upgrade replaced the kernel)
    seal           a VM image's seal, its last step before the export
    seal_lxc       a container image's seal; @SEAL_DROPIN@ stands for config.SEAL_DROPIN
    package_list   the image's installed packages, "name version" per line (the manifest's `packages`)
    owned_check    whether a package owns guest.config_dir, with OWNED_CHECK's exit codes; @DIR@ stands for it
    owner_tool     how check_config_dir_unowned's failures name the owned check's tool ("dpkg -S"; its first word
                   is the program its "no <word> in the image" names)
    no_updates     the image's automatic updates off (no_updates() adds the distribution's and the snapd purge)
    test_hold      a keepAutoUpdates image's test instance: its own updates held while the tests run
    hold_what      how a failed hold is named in the build's failure ("apt's timers")
    cmp            (a, b) -> -1, 0 or 1, as the package manager orders two versions; ValueError for one it wouldn't take
    parse_index    (bytes, name, url) -> {package: newest version}: one of a security index's urls, as fetched
                   from <url> (rpm's, a repomd.xml, fetches the updateinfo it names beside it)
    seen           (instance, packages, index, log) -> {package: {versions}} the build instance's own package manager
                   offers for each fix the image lacks, or None when it couldn't be asked (security_tried)
    bootstrap      a /bin/sh script run in a new build instance before anything else, for a parent without what every
                   step needs (bash): apk's installs it (instance.APK_BOOTSTRAP); "" for none
    """
    name: str
    upgrade: str
    upgrade_what: str
    kernel_boots: str
    old_kernels: str
    seal: str
    seal_lxc: str
    package_list: str
    owned_check: str
    owner_tool: str
    no_updates: str
    test_hold: str
    hold_what: str
    cmp: Callable
    parse_index: Callable
    seen: Callable
    bootstrap: str = ""


FAMILIES = {f.name: f for f in (
    Family(name="deb", upgrade=instance.UPGRADE, upgrade_what="apt full-upgrade",
           kernel_boots=instance.KERNEL_BOOTS_DEB, old_kernels=instance.OLD_KERNELS_DEB, seal=instance.SEAL,
           seal_lxc=instance.SEAL_LXC, package_list=PACKAGE_LIST, owned_check=OWNED_CHECK, owner_tool="dpkg -S",
           no_updates=NO_UPDATES, test_hold=TEST_HOLD_APT, hold_what="apt's timers",
           cmp=deb_cmp, parse_index=deb_index, seen=apt_seen),
    Family(name="rpm", upgrade=instance.UPGRADE_DNF, upgrade_what="dnf upgrade",
           kernel_boots=instance.KERNEL_BOOTS_DNF, old_kernels=instance.OLD_KERNELS_DNF, seal=instance.SEAL_DNF,
           seal_lxc=instance.SEAL_LXC_DNF, package_list=RPM_PACKAGE_LIST, owned_check=OWNED_CHECK_RPM,
           owner_tool="rpm -qa", no_updates=NO_UPDATES_DNF, test_hold=TEST_HOLD_DNF, hold_what="dnf's timers",
           cmp=rpm_cmp, parse_index=rpm_index, seen=dnf_seen),
    Family(name="apk", upgrade=instance.UPGRADE_APK, upgrade_what="apk upgrade",
           kernel_boots=instance.KERNEL_BOOTS_APK, old_kernels="", seal=instance.SEAL_APK,
           seal_lxc=instance.SEAL_LXC_APK, package_list=APK_PACKAGE_LIST, owned_check=OWNED_CHECK_APK,
           owner_tool="apk database", no_updates=NO_UPDATES_APK, test_hold=TEST_HOLD_APK,
           hold_what="apk's periodic job", cmp=apk_cmp, parse_index=apk_index, seen=apk_seen,
           bootstrap=instance.APK_BOOTSTRAP),
)}


def family_of(parent):
    """The package family (FAMILIES) built-in parent <parent>'s images are of."""
    return FAMILIES[parentdefs.BUILTIN[parent].family]


# A container's snakeoil certificate: Proxmox's create (snakeoil_fixup, when the key is there) deletes the template's
# key and installs a unit that makes a new pair at the first boot, so the image's certificate, key and subject-hash
# link would differ in every guest. A container build purges ssl-cert, which makes them, right after the upgrade and
# before the components (one that installs ssl-cert, or something needing it, keeps it), when nothing else needs it:
# simulated first, as PURGE_SNAPD, and kept (said, not failed) when the purge would take another package with it (a
# template's mail server, say); the baseline then skips the pair instead (BASELINE_SKIP_SNAKEOIL). Purged, the pair,
# its hash link and Proxmox's unit (left by the build container's own create) go too: with no key in the image, a
# guest's create installs no unit. So does the ssl-cert.service drop-in a parent image built here holds
# (SSL_CERT_EARLY, as <unit_prefix>-early.conf: purge_ssl_cert()), now for a unit that no longer exists, with its
# directory when nothing else is in it. One named under an older unit_prefix (the prefix changed between the
# parent's build and this one) goes too, but only when it's byte for byte SSL_CERT_EARLY, so identifiably
# pvebakery's: an edited one, or another *-early.conf, stays.
# A parent without ssl-cert: nothing to do.
PURGE_SSL_CERT = """set -eu
export DEBIAN_FRONTEND=noninteractive
dpkg-query -W -f '${Status}' ssl-cert 2>/dev/null | grep -qx 'install ok installed' || exit 0
sim=$(apt-get -s -o Debug::NoLocking=1 purge ssl-cert)   # a failed simulation stops the step (set -e)
others=$(printf '%s\\n' "$sim" | awk '($1 == "Purg" || $1 == "Remv") && $2 != "ssl-cert" {print $2}')
if [ -n "$others" ]; then
  echo "ssl-cert kept: purging it would also remove $(printf '%s' "$others" | tr '\\n' ' '); the baseline skips"
  echo "its snakeoil pair"
  exit 0
fi
apt-get -o DPkg::Lock::Timeout=600 purge -y -q ssl-cert
if [ -d /etc/ssl/certs ]; then
  find /etc/ssl/certs -maxdepth 1 -type l -lname '*ssl-cert-snakeoil.pem' -delete
fi
rm -f /etc/ssl/certs/ssl-cert-snakeoil.pem /etc/ssl/private/ssl-cert-snakeoil.key \\
  /etc/systemd/system/first-boot-complete.target.wants/proxmox-regenerate-snakeoil.service \\
  /etc/systemd/system/proxmox-regenerate-snakeoil.service \\
  /etc/systemd/system/ssl-cert.service.d/@SSL_CERT_DROPIN@
for f in /etc/systemd/system/ssl-cert.service.d/*-early.conf; do   # an older prefix's, if it's exactly ours
  if [ -f "$f" ] && [ ! -L "$f" ] && printf '%s' '@SSL_CERT_EARLY@' | cmp -s - "$f"; then
    rm -f -- "$f"
  fi
done
rmdir /etc/systemd/system/first-boot-complete.target.wants 2>/dev/null || true
rmdir /etc/systemd/system/ssl-cert.service.d 2>/dev/null || true
echo "ssl-cert purged"
"""


def purge_ssl_cert():
    """PURGE_SSL_CERT with the drop-in it removes named <unit_prefix>-early.conf (config.UNIT_PREFIX, read at each
    call), as strip_snakeoil() writes it, and SSL_CERT_EARLY, which an older prefix's must match to go too."""
    return (PURGE_SSL_CERT.replace("@SSL_CERT_DROPIN@", config.UNIT_PREFIX + "-early.conf")
            .replace("@SSL_CERT_EARLY@", SSL_CERT_EARLY))


# A container image that keeps ssl-cert (PURGE_SSL_CERT kept it) holds the snakeoil pair the build container's first
# boot made, its hash link, and Proxmox's first-boot unit (left by the build container's `pct create`). Where the
# package has its own ssl-cert.service, enabled (Ubuntu's: it runs when the key is missing), every guest's first boot
# then ran both units, Proxmox's (installed by the guest's create, which found the key) and ssl-cert's (started by the
# key the create deleted): both run make-ssl-cert, which takes debconf's lock, so one failed, and the image's hash
# link was left beside the guest's new one. So, right before the seal (after the components: nothing reboots in
# between to make the pair again), the image loses the pair, its hash links and Proxmox's unit: no key for a guest's
# create to find, so no Proxmox unit, and ssl-cert.service makes the guest's own pair alone at its first boot; and no
# image holds a private key. Without such a unit, Proxmox's is the only one that makes a guest's pair: kept as it is
# (a same-identity refresh, which has no create, installs it itself: guest.CtGuest.first_boot).
# Where the pair goes, a drop-in goes in (SSL_CERT_EARLY, as <unit_prefix>-early.conf: strip_snakeoil()), so the
# guest's pair is there before any ordinary service starts: the package's unit has only the default dependencies
# (after sysinit.target, before multi-user.target), so a service that reads the pair and doesn't wait for the
# network could start before it and fail. With it, ssl-cert.service runs between sysinit.target and basic.target,
# which every service with default dependencies (socket- and timer-started ones too) waits for. After
# sysinit.target, not before it: make-ssl-cert writes its temporary files in /tmp, which systemd-tmpfiles-setup
# empties at boot during sysinit.target, and it needs /etc, /usr and debconf's /var/cache/debconf mounted and
# writable. DefaultDependencies=no, or the default After=basic.target would make a cycle; Conflicts= and Before=
# shutdown.target give back what that drops, as systemd's own early units do. A oneshot has no start timeout of its
# own, and a hung make-ssl-cert would now hold up every service (sshd too), not only multi-user.target:
# TimeoutStartSec, under [Service] (systemd ignores it under [Unit]), ends the wait (it runs in well under a second).
# The drop-in is part of the image: the baseline records it.
SSL_CERT_EARLY = """[Unit]
DefaultDependencies=no
After=sysinit.target
Before=basic.target shutdown.target
Conflicts=shutdown.target

[Service]
TimeoutStartSec=2min
"""
STRIP_SNAKEOIL = """set -eu
dpkg-query -W -f '${Status}' ssl-cert 2>/dev/null | grep -qx 'install ok installed' || exit 0
if [ "$(systemctl is-enabled ssl-cert.service 2>/dev/null || true)" != enabled ]; then
  echo "snakeoil pair kept: no enabled ssl-cert.service, so Proxmox's first-boot unit makes each guest's"
  exit 0
fi
if [ -d /etc/ssl/certs ]; then
  find /etc/ssl/certs -maxdepth 1 -type l \\
    \\( -lname ssl-cert-snakeoil.pem -o -lname /etc/ssl/certs/ssl-cert-snakeoil.pem \\) -delete
fi
rm -f /etc/ssl/certs/ssl-cert-snakeoil.pem /etc/ssl/private/ssl-cert-snakeoil.key \\
  /etc/systemd/system/first-boot-complete.target.wants/proxmox-regenerate-snakeoil.service \\
  /etc/systemd/system/proxmox-regenerate-snakeoil.service
rmdir /etc/systemd/system/first-boot-complete.target.wants 2>/dev/null || true
echo "snakeoil pair removed from the image: ssl-cert.service makes each guest's at its first boot"
mkdir -p /etc/systemd/system/ssl-cert.service.d
chmod 0755 /etc/systemd/system/ssl-cert.service.d
printf '%s' '@SSL_CERT_EARLY@' > /etc/systemd/system/ssl-cert.service.d/@SSL_CERT_DROPIN@
chmod 0644 /etc/systemd/system/ssl-cert.service.d/@SSL_CERT_DROPIN@
echo "ssl-cert.service.d/@SSL_CERT_DROPIN@ written: ssl-cert.service runs before basic.target"
"""


def strip_snakeoil():
    """STRIP_SNAKEOIL with its drop-in: SSL_CERT_EARLY, named <unit_prefix>-early.conf (config.UNIT_PREFIX, read at
    each call)."""
    return (STRIP_SNAKEOIL.replace("@SSL_CERT_EARLY@", SSL_CERT_EARLY)
            .replace("@SSL_CERT_DROPIN@", config.UNIT_PREFIX + "-early.conf"))


BASELINE_MAX = 512 << 20   # bytes a baseline's file list or metadata may decompress to


def gunzip_capped(data, limit=BASELINE_MAX):
    """gzip.decompress(<data>), refusing (ValueError) output over <limit> bytes: the instance made <data>, and a small
    gzip can decompress to gigabytes. A cut stream raises EOFError, as gzip.decompress does."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, limit + 1)
    except zlib.error as e:   # a bad header or CRC: what gzip.decompress raised as BadGzipFile, an OSError
        raise OSError(f"not a whole gzip stream ({e})") from None
    if len(out) > limit or d.unconsumed_tail:
        raise ValueError(f"over {limit} bytes decompressed")
    if not d.eof:
        raise EOFError("the gzip stream is cut short")
    if d.unused_data:
        raise ValueError("data after the gzip stream")
    return out


def record_baseline(inst, log, skip=BASELINE_SKIP, skip_links=(), skip_shm=()):
    """The image's system files, read in the build instance just before it's shut down, through the same exec wrapper
    as every step (a container's too: paths and content as it sees them, as a read of the mapped root would):
    each regular file's sha256 and every entry's metadata, less <skip>, the symlinks <skip_links> matches and the exact
    paths <skip_shm> names (an audit checks those by match_skip_shm instead). Returns the baseline (gzip'd; v4 with
    <skip_shm>, else v3: baseline_format) and its file count. The two lines are 5.7 MB for an Ubuntu 24.04 image, more
    than one agent answer carries, so they come back through a file in the instance, in chunks checked against its
    size and sha256 (Instance.exec_large). Output short, cut or that doesn't decode fails the build rather than
    recording half a baseline.

    v3 layout (v2's, with match_skip's code rule): `#` header lines (version, paths, skip, meta-skip, skip-link), the
    `sha256sum` lines, `# meta`, then the metadata records as find printed them (NUL-separated, so any file name
    passes). v4's: v3's with a `# skip-shm:` line after skip-link."""
    if any(not SHM_RULE.fullmatch(r) for r in skip_shm):
        raise instance.BuildFailed("build", "baseline", f"a skip-shm rule isn't an exact -shm path: {skip_shm}")
    try:
        code, out, err = inst.exec_large(baseline_script(), 600, "build-baseline")
    except instance.OutputCut as e:
        raise instance.BuildFailed("build", "baseline", f"the file list didn't arrive whole ({e})") from None
    if code != 0:
        raise instance.BuildFailed("build", "baseline", ("timed out" if code is None else f"exit {code}") + ": "
                          + common.tail(err, 3))
    try:
        lines = out.strip().split("\n")
        if len(lines) != 2:
            raise ValueError("not two lines")
        sums, meta = (gunzip_capped(base64.b64decode(x, validate=True)) for x in lines)
        records = meta_records(meta)
    except (ValueError, OSError, EOFError) as e:   # binascii.Error is a ValueError; a cut gzip is EOFError/OSError
        raise instance.BuildFailed("build", "baseline", f"the file list didn't arrive whole ({type(e).__name__})") from None
    kept = [x for x in sums.split(b"\n") if x and not match_skip(sum_name(x), skip) and sum_name(x) not in skip_shm]
    def kept_entry(head, path, target):
        p = path.decode("utf-8", "surrogateescape")
        return not match_skip(p, skip) and p not in skip_shm and not (
            head.startswith("l ") and match_skip_link(p, target.decode("utf-8", "surrogateescape"), skip_links))
    entries = [r for r in records if kept_entry(*r)]
    log.line(f"build-baseline: {len(kept)} files, {len(entries)} entries")
    # The rules travel with the list, so an audit reads exactly the paths and skips this build used.
    header = (f"# {config.BASELINE_HEADER} baseline v{baseline_format(skip_shm)}\n"
              f"# paths: {' '.join(BASELINE_PATHS)}\n"
              f"# skip: {' '.join(skip)}\n"
              f"# meta-skip: {' '.join(BASELINE_META_SKIP)}\n"
              # no trailing space when there are none (every VM's, a container's whose ssl-cert was purged)
              f"# skip-link:{''.join(' ' + r for r in skip_links)}\n"
              # v4's own line, after skip-link, only with rules: a v3 baseline is exactly as before
              + (f"# skip-shm: {' '.join(skip_shm)}\n" if skip_shm else "")).encode()
    body = b"\n".join(kept) + b"\n# meta\n" + b"".join(b"%s\0%s\0%s\0" % (h.encode(), p, t) for h, p, t in entries)
    return gzip.compress(header + body, mtime=0), len(kept)


# ---- the CVE scan: each parent's own scanner (parentdefs.SCANNERS), never zero when it can't tell ----------------
# debsecan: the test instance's first boot runs cloud-init's own apt-get update: wait for it, as UPGRADE does, or the
# scan's update fails on the lists lock (exit 100). The suite is the parent's release.
CVE_SCAN = """set -eu
export DEBIAN_FRONTEND=noninteractive
cloud-init status --wait >/dev/null || true
apt-get -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 update >/dev/null
apt-get -o DPkg::Lock::Timeout=600 install -y -q --no-install-recommends debsecan >/dev/null
debsecan --suite "$(. /etc/os-release && echo "$VERSION_CODENAME")" --format summary --only-fixed
"""
# debsecan's summary format: one line per vulnerability, "<CVE-… or TEMP-…> <package>", then its flags in brackets
# if it has any. Any other non-blank line means the format isn't the one these counts assume.
DEBSECAN_LINE = re.compile(r"(CVE-\d{4}-\d+|TEMP-\d+-[0-9A-Fa-f]+) \S+( \(.*\))?")


def parse_debsecan(out):
    """debsecan's summary as counts ({fixable, high, remote}); ValueError on a line that isn't a summary line, so
    output in another format is never counted as zero. No lines at all is zero: debsecan found nothing fixable."""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    bad = next((x for x in lines if not DEBSECAN_LINE.fullmatch(x)), None)
    if bad is not None:
        raise ValueError(f"not a debsecan summary line: {bad[:200]}")
    return {"fixable": len(lines), "high": sum("high urgency" in x for x in lines),
            "remote": sum("remotely exploitable" in x for x in lines)}


# ubuntu-oval: Canonical's USN OVAL (one definition per Ubuntu security notice, each true when the image lacks that
# notice's fixed versions), evaluated with oscap, which the test instance installs from Ubuntu's universe. The file
# comes from security-metadata.canonical.com over HTTPS only: Canonical publishes no signature or checksum for it. A
# tampered file can only misreport the counts (the instance is thrown away), and the extract below refuses one that
# isn't this release's, is older than OVAL_MAX_AGE_DAYS, or leaves any notice evaluated as error or unknown. oscap exits
# 0 whatever it found, so the true notices are read from its results file, against the notices' metadata in the OVAL
# file (OVAL_EXTRACT, run with the image's own python3), and printed one per line for parse_oval.
OVAL_URL = "https://security-metadata.canonical.com/oval/com.ubuntu.{codename}.usn.oval.xml.bz2"
OVAL_MAX_AGE_DAYS = 14
# argv: the OVAL file, oscap's results, the release's codename (AlmaLinux's: its major version), the oldest the file
# may be (days), and whose file it is: ubuntu (the default) or almalinux. Prints
# `oval <timestamp> <codename> <notices> <true>`, then for each true notice `usn <USN-…|-> <free|pro> <cves>` (an
# AlmaLinux one `alsa <ALSA-…> free <cves>`; cves
# `<CVE-…>:<priority>:<CVSS attack vector N, A, L, P or ->`, comma-separated, or -), then `end <true>`. Exits 3, the
# reason on stderr, when it can't tell (an XML file it can't read included, or no notice saying "No subscription
# required": every release's file has notices with a free fix, so none means Canonical reworded it, and notices with
# both kinds of fix would count as Pro, hiding fixable CVEs. "Available with Ubuntu Pro" reworded alone counts Pro-only
# notices as free: more fixable, never fewer, and a new release may have no Pro-only notice, so its absence isn't
# refused). AlmaLinux's advisories are all free, and its CVEs carry Red Hat's impact (Low, Moderate, Important,
# Critical), read as Ubuntu's priorities (low, medium, high, critical), and a CVSS 3 vector.
OVAL_EXTRACT = r"""
import datetime, re, sys
import xml.etree.ElementTree as ET
D = "{http://oval.mitre.org/XMLSchema/oval-definitions-5}"
C = "{http://oval.mitre.org/XMLSchema/oval-common-5}"
R = "{http://oval.mitre.org/XMLSchema/oval-results-5}"


def fail(why):
    print(f"oval: {why}", file=sys.stderr)
    sys.exit(3)


def parse(path):
    try:
        yield from ET.iterparse(path)
    except (ET.ParseError, OSError) as e:
        fail(f"can't read {path}: {e}")


oval, results, codename, max_age = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
alma = (sys.argv[5] if len(sys.argv) > 5 else "ubuntu") == "almalinux"
# AlmaLinux's definition ids carry no release: its file is the release's only by its URL (the image's own major).
prefix = "oval:org.almalinux.alsa:def:" if alma else f"oval:com.ubuntu.{codename}:def:"
IMPACT = {"low": "low", "moderate": "medium", "important": "high", "critical": "critical"}
stamp, notices, free_notices = None, {}, 0
for _, el in parse(oval):
    if el.tag == C + "timestamp" and stamp is None:
        stamp = (el.text or "").strip()
    elif el.tag == D + "definition":
        if el.get("class") == "patch":
            if not (el.get("id") or "").startswith(prefix):
                fail(f"definition {el.get('id')!r} isn't one of {codename}'s")
            md = el.find(D + "metadata")
            if md is None:
                fail(f"definition {el.get('id')} has no metadata")
            if alma:   # every ALSA is free; one with no ALSA reference is still counted, as "-"
                alsa = next((r.get("ref_id") for r in md.iter(D + "reference") if r.get("source") == "ALSA"), None)
                cves = []
                for c in md.iter(D + "cve"):
                    av = re.search(r"/AV:([NALP])(/|$)", c.get("cvss3") or "")
                    prio = IMPACT.get((c.get("impact") or "").lower(), "-")
                    cves.append(f"{(c.text or '').strip()}:{prio}:{av.group(1) if av else '-'}")
                free_notices += 1
                notices[el.get("id")] = (alsa or "-", False, cves)
                el.clear()
                continue
            usn = next((r.get("ref_id") for r in md.iter(D + "reference") if r.get("source") == "USN"), None) or "-"
            desc = md.findtext(D + "description") or ""
            # A notice is free if any of its fixes needs no subscription (decided per notice, not per package);
            # Livepatch notices (LSN-..., no USN) are a Pro service
            free_fix, pro_fix = "No subscription required" in desc, "Available with Ubuntu Pro" in desc
            free_notices += free_fix
            pro = (usn == "-" or pro_fix) and not free_fix
            cves = []
            for c in md.iter(D + "cve"):
                av = re.search(r"/AV:([NALP])(/|$)", c.get("cvss_vector") or "")
                cves.append(f"{(c.text or '').strip()}:{c.get('priority') or '-'}:{av.group(1) if av else '-'}")
            notices[el.get("id")] = (usn, pro, cves)
        el.clear()
    elif not el.tag.startswith((D, C)):   # tests, objects and states: not needed here
        el.clear()
if not stamp:
    fail("no generator timestamp")
if notices and not free_notices:   # reworded: a notice with a free fix and a Pro one would count as Pro
    fail(f"none of the {len(notices)} notices says 'No subscription required': can't tell free from Pro")
try:
    made = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
except ValueError:
    fail(f"generator timestamp {stamp!r} isn't a time")
if made.tzinfo is None:
    made = made.replace(tzinfo=datetime.timezone.utc)
if datetime.datetime.now(datetime.timezone.utc) - made > datetime.timedelta(days=max_age):
    fail(f"the OVAL file is from {stamp}, older than {max_age} days")
got = {}
for _, el in parse(results):
    if el.tag == R + "definition" and el.get("definition_id") in notices:
        got[el.get("definition_id")] = el.get("result")
    el.clear()
missing = [d for d in notices if d not in got]
if missing:
    fail(f"{len(missing)} notice(s) not in oscap's results, e.g. {missing[0]}")
odd = sorted(d for d, r in got.items() if r not in ("true", "false"))
if odd:
    fail(f"{len(odd)} notice(s) evaluated as {got[odd[0]]}, e.g. {odd[0]}")
true = [d for d in notices if got[d] == "true"]
print(f"oval {stamp} {codename} {len(notices)} {len(true)}")
for d in true:
    usn, pro, cves = notices[d]
    print(f"{'alsa' if alma else 'usn'} {usn} {'pro' if pro else 'free'} {','.join(cves) or '-'}")
print(f"end {len(true)}")
"""
# The codename is the image's own (os-release), checked to be letters before it goes into the URL.
OVAL_SCAN = f"""set -eu
export DEBIAN_FRONTEND=noninteractive
cloud-init status --wait >/dev/null || true
apt-get -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 update >/dev/null
apt-get -o DPkg::Lock::Timeout=600 install -y -q --no-install-recommends openscap-scanner curl bzip2 python3 >/dev/null
codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
case "$codename" in ''|*[!a-z]*) echo "not a release codename: $codename" >&2; exit 3;; esac
d=$(mktemp -d)
curl -fsS --proto '=https' --tlsv1.2 --retry 2 --max-time 120 -o "$d/oval.xml.bz2" \\
  "{OVAL_URL.replace('{codename}', '$codename')}"
bunzip2 "$d/oval.xml.bz2"
oscap oval eval --without-syschar --results "$d/results.xml" "$d/oval.xml" >/dev/null
cat > "$d/extract.py" <<'PVEBAKERY_OVAL_EOF'
{OVAL_EXTRACT}PVEBAKERY_OVAL_EOF
python3 -I "$d/extract.py" "$d/oval.xml" "$d/results.xml" "$codename" {OVAL_MAX_AGE_DAYS}
rm -rf "$d"
"""
# almalinux-oval: the same evaluation with AlmaLinux's ALSA OVAL (one definition per AlmaLinux security advisory),
# oscap from AppStream, for the image's own major version (os-release's VERSION_ID, digits only). The same terms as
# Canonical's file: HTTPS only (AlmaLinux signs its repositories' packages, not this file), the same age and evaluation
# checks, and the instance thrown away.
ALMA_OVAL_URL = "https://security.almalinux.org/oval/org.almalinux.alsa-{major}.xml.bz2"
ALMA_OVAL_SCAN = f"""set -eu
cloud-init status --wait >/dev/null 2>&1 || true
dnf -y -q install openscap-scanner bzip2 python3 >/dev/null
command -v curl >/dev/null || dnf -y -q install curl >/dev/null
major=$(. /etc/os-release && echo "${{VERSION_ID%%.*}}")
case "$major" in ''|*[!0-9]*) echo "not a release major version: $major" >&2; exit 3;; esac
d=$(mktemp -d)
curl -fsS --proto '=https' --tlsv1.2 --retry 2 --max-time 120 -o "$d/oval.xml.bz2" \\
  "{ALMA_OVAL_URL.replace('{major}', '$major')}"
bunzip2 "$d/oval.xml.bz2"
oscap oval eval --without-syschar --results "$d/results.xml" "$d/oval.xml" >/dev/null
cat > "$d/extract.py" <<'PVEBAKERY_OVAL_EOF'
{OVAL_EXTRACT}PVEBAKERY_OVAL_EOF
python3 -I "$d/extract.py" "$d/oval.xml" "$d/results.xml" "$major" {OVAL_MAX_AGE_DAYS} almalinux
rm -rf "$d"
"""
OVAL_HEADER = re.compile(r"oval (\S+) ([a-z0-9]+) (\d+) (\d+)")
OVAL_CVE = r"CVE-\d{4}-\d+:(?:[a-z]+|-):[NALP-]"
OVAL_LINE = re.compile(rf"(?:usn (?:USN-\d+-\d+|-)|alsa (?:ALSA-\d{{4}}:\d+|-)) (free|pro) "
                       rf"(-|{OVAL_CVE}(?:,{OVAL_CVE})*)")
OVAL_MIN_NOTICES = 100   # a release's USN or ALSA OVAL lists hundreds: fewer is a format change, not a clean image


def parse_oval(out):
    """OVAL_SCAN's (or ALMA_OVAL_SCAN's) output as counts, {fixable, high, remote, pro}. fixable: the distinct CVEs
    of the true notices whose fix needs no subscription (as debsecan --only-fixed counts what the archive can fix);
    high: those of priority high or critical; remote: those whose CVSS attack vector is the network; pro: the further
    CVEs whose only fix is in Ubuntu Pro (ESM) or Livepatch. The split is per notice: a notice with any fix that needs
    no subscription counts as free, all its CVEs with it. ValueError on anything else (no summary, a line that isn't a
    notice, counts that don't agree, fewer notices than OVAL_MIN_NOTICES), so output in another format is never
    counted as zero."""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    if len(lines) < 2:
        raise ValueError("no OVAL summary")
    head, end = OVAL_HEADER.fullmatch(lines[0]), re.fullmatch(r"end (\d+)", lines[-1])
    if not head or not end:
        raise ValueError(f"not an OVAL summary: {lines[0][:200]!r} … {lines[-1][:200]!r}")
    body = lines[1:-1]
    bad = next((x for x in body if not OVAL_LINE.fullmatch(x)), None)
    if bad is not None:
        raise ValueError(f"not an OVAL notice line: {bad[:200]}")
    notices, true = int(head.group(3)), int(head.group(4))
    if not true == int(end.group(1)) == len(body):
        raise ValueError(f"{len(body)} notice lines, but the summary says {true} and {end.group(1)}")
    if notices < OVAL_MIN_NOTICES:
        raise ValueError(f"only {notices} notices evaluated (fewer than {OVAL_MIN_NOTICES})")
    free, pro = {}, {}
    for x in body:
        _, _, sub, cves = x.split(" ")
        for c in [] if cves == "-" else cves.split(","):
            cve, prio, av = c.split(":")
            (pro if sub == "pro" else free)[cve] = (prio, av)
    pro = {c: v for c, v in pro.items() if c not in free}
    return {"fixable": len(free), "high": sum(p in ("high", "critical") for p, _ in free.values()),
            "remote": sum(av == "N" for _, av in free.values()), "pro": len(pro)}


# rocky-updateinfo: for a release with no OVAL (Rocky Linux 10's, checked 2026-12-17), the test instance's own dnf
# lists the security advisories its installed packages lack, from its repositories' updateinfo (the same advisories
# the security index reads), one line per CVE (scans/updateinfo-scan.sh). dnf checks the repositories' metadata
# against their repomd.xml as it always does; the instance is thrown away. Counted as the OVAL scans count: distinct
# CVEs, high those of an Important or Critical advisory. updateinfo carries no CVSS vector, so `remote` is null (can't
# tell), never 0; and an advisory listing no CVE has no CVE line, so isn't counted.
SCANS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scans")   # the scans kept as .sh files


def scan_script(name):
    """A scan's script, <name> a file in SCANS: ASCII, as the guest agent takes nothing else (UnicodeDecodeError)."""
    with open(os.path.join(SCANS, name), encoding="ascii") as f:
        return f.read()


UPDATEINFO_SCAN = scan_script("updateinfo-scan.sh")
UPDATEINFO_HEADER = re.compile(r"updateinfo (\d+)")
# dnf 4's `updateinfo list --with-cve` line (Rocky Linux 10's dnf is 4.20, checked 2026-12-17): a reference id, the
# advisory's label (its severity, or Unknown, then /Sec.), the package's NEVRA; columns padded with spaces. dnf skips
# only bugzilla references there, so each advisory also lists its own (RLSA-...), its vendor's (RHSA-...) and its
# licence's (`other`: CC-BY-4.0, every Rocky advisory, checked 2026-12-17): only the CVE ids are counted
UPDATEINFO_LINE = re.compile(r"(\S+) +(Critical|Important|Moderate|Low|Unknown)/Sec\. +(\S+)")
UPDATEINFO_CVE = re.compile(r"CVE-\d{4}-\d+")
UPDATEINFO_MIN = 100   # a release's repositories list hundreds of security advisories: fewer means dnf read none


def parse_updateinfo_scan(out):
    """UPDATEINFO_SCAN's output as counts, {fixable, high, remote}: fixable the distinct CVEs of the security
    advisories the image lacks (dnf's lines for their other references, RLSA, RHSA and the like, read but not
    counted), high those of any Important or Critical one, remote None (updateinfo has no CVSS
    vector: unknown, not 0). ValueError on anything else (no header or end, a line that isn't dnf's, fewer advisory
    lines known than UPDATEINFO_MIN), so output in another format, or a dnf that read no updateinfo, is never counted
    as zero."""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    if len(lines) < 2:
        raise ValueError("no updateinfo summary")
    head = UPDATEINFO_HEADER.fullmatch(lines[0])
    if not head or lines[-1] != "end":
        raise ValueError(f"not an updateinfo summary: {lines[0][:200]!r} ... {lines[-1][:200]!r}")
    if int(head.group(1)) < UPDATEINFO_MIN:
        raise ValueError(f"only {head.group(1)} security advisory lines known (fewer than {UPDATEINFO_MIN}): "
                         f"dnf read no updateinfo")
    cves = {}
    for x in lines[1:-1]:
        m = UPDATEINFO_LINE.fullmatch(x)
        if not m:
            raise ValueError(f"not a dnf updateinfo line: {x[:200]}")
        if UPDATEINFO_CVE.fullmatch(m.group(1)):   # the advisory's other references: not CVEs
            cves[m.group(1)] = cves.get(m.group(1), False) or m.group(2) in ("Important", "Critical")
    return {"fixable": len(cves), "high": sum(cves.values()), "remote": None}


# alpine-secdb: Alpine publishes no OVAL, and apk has no CVE query, so the test instance only lists what it has
# installed, each package with its version and origin (scans/apk-scan.sh, from apk's installed database), and the
# release it is (/etc/alpine-release); pvebakery fetches that release's secdb, main and community, over HTTPS (the
# files the security index reads), and counts the distinct CVEs of every fix an installed package lacks: a fixed
# version of its origin newer, in apk's order, than the package's own. The origin comes from the installed database
# itself (`o:`), as apk_index has it from the release's APKINDEX. A fix of "0" isn't one (apk_index's comment). secdb's
# ids aren't all CVEs (GHSA, XSA, ALPINE-, TALOS-, "CVE pending", and compound ones such as "CVE-2016-10013 XSA-204",
# checked 2026-12-17): only the CVE ids in each are counted. secdb has no severity and no CVSS vector, so `high` and
# `remote` are both null (can't tell), never 0.
APK_SCAN = scan_script("apk-scan.sh")
APK_SCAN_HEADER = re.compile(r"alpine (\d+\.\d+)\.\d+")
APK_SCAN_END = re.compile(r"end (\d+)")
APK_SCAN_MIN = 10   # alpine-base alone installs more (the 3.24 template has 34 packages, checked 2026-12-17)
SECDB_FILE = "https://secdb.alpinelinux.org/v{release}/{repo}.json"
SECDB_CVE = re.compile(r"CVE-\d{4}-\d+")


class ScanSourceDown(ValueError):
    """A scanner's own data can't be had (alpine-secdb's secdb unreachable): cve_scan records it as `failed`, the scan
    not run, rather than as `unparsed`."""


def secdb_fetch(url):
    """One secdb file's bytes (a name of its own, where the tests patch it)."""
    return upstream.fetch_raw(url)


def parse_apk_scan(out):
    """APK_SCAN's output as counts, {fixable, high, remote}: fixable the distinct CVEs of the fixes in the release's
    secdb (main and community) that an installed package lacks, high and remote None (secdb has no severity: unknown,
    not 0). ValueError on anything else (no header or end, a count that isn't the lines', fewer packages than
    APK_SCAN_MIN, a line that isn't a package's, a secdb file that isn't that release's and repository's), so output
    in another format is never counted as zero; ScanSourceDown when secdb can't be fetched."""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    if len(lines) < 2:
        raise ValueError("no apk package list")
    head, end = APK_SCAN_HEADER.fullmatch(lines[0]), APK_SCAN_END.fullmatch(lines[-1])
    if not head or not end:
        raise ValueError(f"not an apk package list: {lines[0][:200]!r} ... {lines[-1][:200]!r}")
    pkgs = lines[1:-1]
    if int(end.group(1)) != len(pkgs):
        raise ValueError(f"the list says {end.group(1)} packages, and has {len(pkgs)}")
    if len(pkgs) < APK_SCAN_MIN:
        raise ValueError(f"only {len(pkgs)} packages installed (fewer than {APK_SCAN_MIN}): not a whole list")
    installed = []
    for x in pkgs:
        f = x.split(" ")
        if len(f) != 3 or not APK_NAME.fullmatch(f[0]) or not APK_NAME.fullmatch(f[2]) or not apk_valid(f[1]):
            raise ValueError(f"not an installed package's line: {x[:200]}")
        installed.append(f)
    release = head.group(1)
    fixes = {}   # origin: [(fixed version, its ids)], from both repositories
    for repo in ("main", "community"):
        url = SECDB_FILE.format(release=release, repo=repo)
        try:
            data = secdb_fetch(url)
        except (OSError, http.client.HTTPException) as e:
            raise ScanSourceDown(f"{url} unreadable ({type(e).__name__}: {e})") from None
        got_release, got_repo, entries = secdb_entries(data)
        if (got_release, got_repo) != (f"v{release}", repo):
            raise ValueError(f"{url} holds {got_release} {got_repo}'s fixes")
        for origin, secfixes in entries:
            fixes.setdefault(origin, []).extend((v, ids) for v, ids in secfixes.items()
                                                if v != "0" and apk_valid(v) and isinstance(ids, list))
    cves = set()
    for _, version, origin in installed:
        for fixed, ids in fixes.get(origin, ()):
            if apk_vercmp(version, fixed) < 0:
                cves.update(c for i in ids if isinstance(i, str) for c in SECDB_CVE.findall(i))
    return {"fixable": len(cves), "high": None, "remote": None}


# Each scanner's implementation, by its name in parentdefs.SCANNERS: (script, parser, the manifest's `scanner`). A
# parser returns {fixable, high, remote} (high or remote None where it can't tell: rocky-updateinfo's remote, both
# alpine-secdb's; and may add counts of its own: ubuntu-oval's pro) and raises ValueError on output it doesn't
# understand: cve_scan catches only that (recorded as unparsed; ScanSourceDown, the scanner's own data unreachable,
# as failed), so any other exception would fail the build.
CVE_SCANS = {"debsecan": (CVE_SCAN, parse_debsecan, "debsecan --only-fixed"),
             "ubuntu-oval": (OVAL_SCAN, parse_oval, "oscap oval eval, Canonical USN OVAL"),
             "almalinux-oval": (ALMA_OVAL_SCAN, parse_oval, "oscap oval eval, AlmaLinux ALSA OVAL"),
             "rocky-updateinfo": (UPDATEINFO_SCAN, parse_updateinfo_scan, "dnf updateinfo, Rocky Linux advisories"),
             "alpine-secdb": (APK_SCAN, parse_apk_scan, "apk installed database, Alpine secdb")}

# What `unknown` records, and how a notification says it. A manifest from before `unknown` has only `error`.
UNKNOWN = {"no-scanner": "no scanner for its parent", "failed": "scan didn't run",
           "unparsed": "scanner output not understood"}


# A scan killed out of memory: SIGKILL's exit (128 + 9) from the script (the agent or pct exec still there), or, in a
# VM, the guest agent answering exec-status with "PID <n> does not exist": the OOM kill took the agent's cgroup, systemd
# restarted it, and the new agent never had the scan's PID.
OOM_EXIT = (137,)


def killed_why(sc):
    """What a scan by scanner <sc> killed out of memory records."""
    need = f"memoryMiB of at least {sc.memory}" if sc.memory else "more memoryMiB"
    return f"the scan was killed, likely out of memory: the test instance needs {need}"


def agent_lost_pid(e):
    """<e> (an AgentError) is the agent answering that it has no such PID: it lost the command it started."""
    return re.search(r"\bPID [0-9]+ does not exist", str(e)) is not None


def cve_scan(inst, parent, log):
    """Parent <parent>'s CVE scanner in the test instance (it's thrown away, so installing the scanner there doesn't
    touch the image): the vulnerabilities with a fix in the archive, {fixable, high, remote, scanner} (ubuntu-oval
    adds pro). When it can't
    tell (the parent has no scanner, the scan can't run, or its output doesn't parse) the result is unknown,
    {error, unknown[, scanner]}, never zero, and it's recorded, not a build failure: the scan never blocks. That
    includes the scan killed out of memory (killed_why): its exit 137, or, in a VM, the guest agent losing it (the
    kernel's OOM kill takes the agent's cgroup with it, and systemd restarts the agent): the agent is waited for
    again, so the rest of the test stage can use it."""
    sc = parentdefs.scanner_of(parent)
    if sc is None or sc.name not in CVE_SCANS:
        why = f"no CVE scanner for parent {parent}" if sc is None else f"CVE scanner {sc.name} has no implementation"
        log.line(f"test-cve-scan: {why}: CVEs recorded as unknown")
        return {"error": why, "unknown": "no-scanner"}
    script, parse, label = CVE_SCANS[sc.name]
    try:
        code, out, err = inst.exec(script, 900, "test-cve-scan")
    except instance.BuildFailed as e:
        # Refused before it ran (not ASCII, or over the agent's input-data limit): unknown, not a build failure. An
        # agent error, or an agent call that hangs past its own timeout, isn't caught here and still fails the build
        # (fail closed), except the agent losing the scan's PID; the scan running out of its 900 s is recorded as
        # unknown below.
        if e.stage == "stopped":   # systemd stopping the run: the run ends here
            raise
        log.line(f"test-cve-scan: couldn't run: {e.detail}")
        return {"error": e.detail, "unknown": "failed", "scanner": label}
    except instance.AgentError as e:
        if not agent_lost_pid(e):
            raise
        why = killed_why(sc)
        log.line(f"test-cve-scan: the guest agent lost the scan ({' '.join(str(e).split())[-200:]}): {why}")
        try:
            inst.wait_agent()   # restarted by systemd; measure_reset and the destroy come next
        except instance.BuildFailed as w:
            if w.stage == "stopped":   # systemd stopping the run while it waits: the run ends here
                raise
            log.line(f"test-cve-scan: {w.detail}")
        return {"error": f"the guest agent lost the scan: {why}", "unknown": "failed", "scanner": label}
    log.step("test-cve-scan", out, err)
    if instance.stdout_cut(inst):   # a parser would count only the part that came back
        log.line("test-cve-scan: its output was cut by the guest agent (over its limit): CVEs recorded as unknown")
        return {"error": "output cut by the guest agent", "unknown": "failed", "scanner": label}
    if code in OOM_EXIT:
        log.line(f"test-cve-scan: killed (exit {code}): {killed_why(sc)}")
        return {"error": f"exit {code}: {killed_why(sc)}", "unknown": "failed", "scanner": label}
    if code != 0:
        log.line(f"test-cve-scan: couldn't run ({'timed out' if code is None else f'exit {code}'}): "
                 f"{' '.join(common.tail(err or out, 3).split())[-300:]}")
        return {"error": common.tail(err or out, 3) or f"exit {code}", "unknown": "failed", "scanner": label}
    try:
        result = {**parse(out), "scanner": label}
    except ScanSourceDown as e:
        log.line(f"test-cve-scan: {sc.name}'s data unreachable ({e}): CVEs recorded as unknown")
        return {"error": str(e), "unknown": "failed", "scanner": label}
    except ValueError as e:
        log.line(f"test-cve-scan: {sc.name}'s output not understood ({e}): CVEs recorded as unknown")
        return {"error": str(e), "unknown": "unparsed", "scanner": label}
    log.line(f"test-cve-scan: {result['fixable']} with a fix ({high_text(result['high'])})")
    return result


def high_text(high):
    """A scan's `high` as text: "<n> high", or "severity unknown" for a scanner with no severity (alpine-secdb)."""
    return "severity unknown" if high is None else f"{high} high"


def cve_text(cves):
    """A manifest's `cves` as a notification shows it: its counts, or "CVEs unknown (<why>)" when the scan couldn't
    tell, so an image is never shown as clean because nothing was counted."""
    cves = cves if isinstance(cves, dict) else {}
    if "fixable" in cves:
        return f"{cves['fixable']} CVEs with a fix ({high_text(cves.get('high'))})"
    return f"CVEs unknown ({UNKNOWN.get(cves.get('unknown'), UNKNOWN['failed'])})"


# ---- test secrets and the reset measurement ------------------------------------------------------------------------
TEST_SECRETS = config.CFG["guest.test_secrets_dir"]   # testSecrets in the test instance: tmpfs, gone with it
RESET_ROUNDS = 3


def measure_reset(inst, log):
    """What resetting a guest of this image costs, the way a warm pool resets a worker after every job: a clean
    shutdown and a snapshot `clean` of the quiet disk, a start, then RESET_ROUNDS rounds of rollback (it stops the
    VM), start, and the guest agent answering (polled every second). Seconds per round in the manifest, the median in
    the ✅. Run with qm on this node, so it leaves out any SSH or API hop a pool's dispatcher adds (about a second). A
    measurement that can't run is recorded, not a build failure: the image passed its tests, and the test instance is
    destroyed either way."""
    rounds = []
    try:
        inst.shutdown()
        inst.run([pve.QM, "snapshot", str(inst.vmid), "clean"], timeout=300)
        inst.run([pve.QM, "start", str(inst.vmid)], timeout=120)
        inst.wait_agent()
        for _ in range(RESET_ROUNDS):
            t0 = time.monotonic()
            inst.run([pve.QM, "rollback", str(inst.vmid), "clean"], timeout=300)
            t1 = time.monotonic()
            inst.run([pve.QM, "start", str(inst.vmid)], timeout=120)
            t2 = time.monotonic()
            while True:
                try:
                    inst.run([pve.QM, "agent", str(inst.vmid), "ping"], timeout=5)
                    break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    if time.monotonic() - t2 > instance.AGENT_WAIT:
                        raise instance.BuildFailed("test", "reset", f"guest agent not answering {instance.AGENT_WAIT} s after a start") \
                            from None
                    time.sleep(1)
            t3 = time.monotonic()
            rounds.append({"rollback": round(t1 - t0, 1), "start": round(t2 - t1, 1), "ready": round(t3 - t0, 1)})
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, instance.BuildFailed, RuntimeError, ValueError,
            KeyError) as e:   # the same set build() treats as a stage failure: here only a missing measurement
        if isinstance(e, instance.BuildFailed) and e.stage == "stopped":   # systemd stopping the run: it ends here
            raise
        detail = getattr(e, "detail", None) or common.tail(str(getattr(e, "stderr", None) or e), 3)
        log.line(f"test-reset: couldn't measure: {' '.join(str(detail).split())[-300:]}")
        return {"error": str(detail)[-300:], "rounds": rounds}
    ready = sorted(r["ready"] for r in rounds)
    out = {"rounds": rounds, "median": ready[len(ready) // 2], "worst": ready[-1]}
    log.line(f"test-reset: rollback to guest agent {out['median']} s median, {out['worst']} s worst "
             f"({RESET_ROUNDS} rounds)")
    return out
