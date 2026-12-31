#!/usr/bin/env python3
"""Scan a tree (and optionally its git history) for site data before it is published.

Finds addresses, MACs, key material and tokens that must never reach a public repo, plus the site's own
patterns from a denylist file kept OUTSIDE the repo (a denylist names the site, so it is site data itself).
Exits 1 on any finding, 2 on a usage error or a scan that couldn't run, 0 when clean. Python 3 standard library only.

Run it through tools/scan-site-data.sh; `--help` lists the options.
"""

import argparse
import ipaddress
import os
import re
import subprocess
import sys

# Addresses that are fine to publish: documentation ranges (RFC 5737, RFC 3849), loopback, unspecified,
# netmasks, and the documentation MAC block (RFC 7042).
DOC_V4 = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
DOC_V6 = [ipaddress.ip_network("2001:db8::/32")]
GLOBAL_UNICAST_V6 = ipaddress.ip_network((0x2000 << 112, 3))   # global unicast, built from numbers so this file holds no address
SHARED_V4 = ipaddress.ip_network((0x64400000, 10))   # RFC 6598 carrier-grade NAT, 100.64/10
ALLOWED_V4_TEXT = {"0.0.0.0", "255.255.255.255"}
DOC_MAC = re.compile(r"^00[:-]00[:-]5e[:-]00[:-]53[:-][0-9a-f]{2}$", re.IGNORECASE)

# An address counts beside a letter or an underscore too (host_<ip>, <ip>via), except after a v that starts a word (a
# version). An IPv6 one only beside an underscore: letters beside a "::" are usually code (std::be). A MAC needs its
# separators: twelve bare hex digits are as often a commit id, a digest's piece or a UUID's last group, so a site lists
# its own in its denylist.
IPV4 = re.compile(r"(?<![\d.])(?<!\b[vV])(\d{1,3}(?:\.\d{1,3}){3})(?!\d|\.\d)")
IPV6 = re.compile(r"(?<![0-9A-Za-z:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?![0-9A-Za-z:])")
MAC = re.compile(r"(?<![0-9A-Fa-f:-])([0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\2){4}[0-9A-Fa-f]{2})(?![0-9A-Fa-f:-])")

LINE_END = re.compile(rb"\r\0?\n?|\n")   # CRLF, CR or LF, in UTF-16 too

# (category, regex, redact): redact=True prints only the first characters, so a CI log never repeats a secret.
PATTERNS = [
    ("pem-block", re.compile(r"-----BEGIN [A-Z0-9 ]+-----"), False),
    ("ssh-public-key", re.compile(
        r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com"
        r"|ssh-mldsa(?:44-ed25519|87-p384))(?:-cert(?:-v01@openssh\.com)?)? AAAA[0-9A-Za-z+/]{16,}"), True),
    ("slack-token", re.compile(r"xox[abposr]-[0-9A-Za-z-]{10,}"), True),
    ("slack-app-token", re.compile(r"xapp-\d-[0-9A-Za-z-]{10,}"), True),
    ("slack-webhook", re.compile(r"hooks\.slack\.com/services/T[0-9A-Z]{6,}/B[0-9A-Z]{6,}/[0-9A-Za-z]{16,}"), True),
    ("github-token", re.compile(r"gh[pousr]_[0-9A-Za-z]{30,}"), True),
    ("github-pat", re.compile(r"github_pat_[0-9A-Za-z_]{20,}"), True),
    # A token starts a word: not "ops_" inside an identifier (a test named ..._stops_the_build_...)
    ("1password-token", re.compile(r"(?<![0-9A-Za-z_])ops_[0-9A-Za-z_-]{20,}"), True),
    ("aws-access-key", re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"), True),
    ("proxmox-token", re.compile(r"[\w.-]+@[\w.-]+![\w.-]+=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
     True),
    ("jwt", re.compile(r"eyJ[0-9A-Za-z_-]{10,}\.eyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}"), True),
]


def ipv4_finding(text):
    text = ".".join(str(int(p)) for p in text.split("."))   # zero-padded octets, which ipaddress refuses, are decimal
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return None   # 999.1.1.1 and the like: not an address
    if text in ALLOWED_V4_TEXT or ip.is_loopback or any(ip in n for n in DOC_V4):
        return None
    if text.startswith("255."):   # netmasks
        return None
    if ip.is_private or ip.is_link_local or ip in SHARED_V4:
        return "private-ipv4"
    return "ipv4"   # a public address (a WAN address is site data too)


def ipv6_finding(text):
    if text.count(":") < 2 or "::" not in text and text.count(":") != 7:
        return None
    try:
        ip = ipaddress.IPv6Address(text)
    except ValueError:
        return None
    if ip.is_loopback or ip.is_unspecified or any(ip in n for n in DOC_V6):
        return None
    if ip.is_private or ip.is_link_local:
        return "private-ipv6"
    if ip in GLOBAL_UNICAST_V6 and ip.is_global:
        return "ipv6"
    return None   # reserved ranges: what a slice like a[1::2] parses as


def mac_finding(text):
    low = text.lower().replace("-", ":")
    if DOC_MAC.match(low) or low in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return None
    return "mac"


def scan_line(line, site, allow):
    """Yield (category, match, redact) for one line."""
    found = []
    for m in IPV4.finditer(line):
        cat = ipv4_finding(m.group(1))
        if cat:
            found.append((cat, m.group(1), False))
    for m in IPV6.finditer(line):
        cat = ipv6_finding(m.group(1))
        if cat:
            found.append((cat, m.group(1), False))
    for m in MAC.finditer(line):
        cat = mac_finding(m.group(1))
        if cat:
            found.append((cat, m.group(1), False))
    for cat, rx, redact in PATTERNS:
        for m in rx.finditer(line):
            found.append((cat, m.group(0), redact))
    for rx in site:
        for m in rx.finditer(line):
            found.append(("site-pattern", m.group(0), False))
    for cat, text, redact in found:
        if not any(a.search(text) for a in allow):
            yield cat, text, redact


def scan_bytes(raw, site, allow):
    """scan_line's findings, each once, for one line of a file as bytes. One that holds NULs is read both as it is (they
    end the strings in a binary) and without them (UTF-16's every other byte, which would hide what's between)."""
    found = {}
    for data in (raw, raw.replace(b"\0", b"")) if b"\0" in raw else (raw,):
        found |= dict.fromkeys(scan_line(data.decode("utf-8", "replace").rstrip("\r"), site, allow))
    return list(found)


def show(text, redact):
    return text[:6] + "…(redacted)" if redact else text


def load_patterns(paths, what):
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                for n, raw in enumerate(f, 1):
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    try:
                        out.append(re.compile(line, re.IGNORECASE))
                    except re.error as e:
                        die(f"{what} {p}:{n}: bad regex: {e}")
        except OSError as e:
            die(f"can't read {what} {p}: {e.strerror}")
        except UnicodeDecodeError:
            die(f"can't read {what} {p}: not UTF-8")
    return out


def is_git(root):
    r = subprocess.run(["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
                       check=False, capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "true"


def tree_files(root):
    if is_git(root):
        r = subprocess.run(["git", "-C", root, "ls-files", "-z", "-co", "--exclude-standard"],
                           capture_output=True, check=True)
        return [os.path.join(root, p) for p in r.stdout.decode().split("\0") if p]
    files = []
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        files += [os.path.join(d, n) for n in names]
    return files


def scan_tree(root, site, allow, skip):
    """Every file's path and content, a binary's bytes and UTF-16 text included. A symlink's content is its target's
    name, as git has it: what it points to isn't read. <skip>, the denylists' real paths, are left out, but never a
    symlink to one: its name and target are published too."""
    hits = 0
    for path in sorted(tree_files(root)):
        link = os.path.islink(path)
        if not link and (os.path.realpath(path) in skip or not os.path.isfile(path)):
            continue
        rel = os.path.relpath(path, root)
        for cat, text, redact in scan_line(rel, site, allow):
            print(f"{show(rel, redact)}: in its path: {cat}: {show(text, redact)}")
            hits += 1
        try:
            if link:
                data = os.fsencode(os.readlink(path))
            else:
                with open(path, "rb") as f:
                    data = f.read()
        except OSError as e:
            print(f"{path}: can't read: {e.strerror}", file=sys.stderr)
            hits += 1
            continue
        for n, line in enumerate(LINE_END.split(data), 1):
            for cat, text, redact in scan_bytes(line, site, allow):
                print(f"{rel}:{n}: {cat}: {show(text, redact)}")
                hits += 1
    return hits


def die(msg):
    """A usage error or a scan that couldn't run (a bad, unreadable or non-UTF-8 list, --history outside a work tree,
    git missing or failing): the message on stderr and exit 2, never 1, which means a finding."""
    print(f"scan-site-data: {msg}", file=sys.stderr)
    sys.exit(2)


def scan_history(root, site, allow):
    """Every commit on every ref: author, committer, message and the whole patch (removed lines too). --cc shows a
    merge commit's own changes. --text: a .gitattributes `-diff` or `binary` can't hide a patch, and a binary file's
    bytes are scanned too, line by line (a false finding at worst), never just "Binary files differ". UTF-16 text is
    read as in the tree (scan_bytes)."""
    if not is_git(root):
        die(f"--history: {root} isn't a git work tree")
    # core.attributesFile=/dev/null and GIT_ATTR_NOSYSTEM: the user's global attributes (*.lock binary) and the
    # system-wide attributes file ($(prefix)/etc/gitattributes) can't hide a patch either
    cmd = ["git", "-C", root, "-c", "core.attributesFile=/dev/null", "log", "--all", "-p", "--text", "--cc",
           "--no-color", "--no-ext-diff", "--no-textconv",
           "--format=@@scan-commit %H%n%an <%ae>%n%cn <%ce>%n%B"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, env=dict(os.environ, GIT_ATTR_NOSYSTEM="1"))
    hits, commit = 0, "?"
    for raw in proc.stdout:
        line = raw.rstrip(b"\n")
        if line.startswith(b"@@scan-commit "):
            commit = line.split()[1][:12].decode("ascii", "replace")
            continue
        for cat, text, redact in scan_bytes(line, site, allow):
            print(f"history {commit}: {cat}: {show(text, redact)}")
            hits += 1
    if proc.wait() != 0:
        die("git log failed")
    return hits


def main():
    ap = argparse.ArgumentParser(
        prog="scan-site-data.sh",
        description="Scan a tree for site data: private and public IPv4/IPv6 addresses (documentation ranges "
                    "allowed), MACs, PEM and SSH key material, tokens, and the site's own patterns.")
    ap.add_argument("path", nargs="?", default=".", help="tree to scan (default: .); a git work tree scans its "
                    "tracked and untracked, not-ignored files, their paths too")
    ap.add_argument("--history", action="store_true", help="also scan every commit on every ref (git log --all -p)")
    ap.add_argument("--denylist", action="append", default=[], metavar="FILE",
                    help="site patterns, one case-insensitive Python regex per line (# comments); keep this file "
                         "outside the repo. Repeatable; also $PVEBAKERY_SCAN_DENYLIST")
    ap.add_argument("--allow", action="append", default=[], metavar="FILE",
                    help="regexes; a finding whose matched text matches one is ignored. Repeatable")
    a = ap.parse_args()
    if not os.path.isdir(a.path):
        ap.error(f"not a directory: {a.path}")
    env = os.environ.get("PVEBAKERY_SCAN_DENYLIST")
    deny = a.denylist + ([env] if env else [])
    site = load_patterns(deny, "denylist")
    allow = load_patterns(a.allow, "allowlist")
    skip = {os.path.realpath(p) for p in deny}   # a denylist inside the tree would match itself
    hits = scan_tree(a.path, site, allow, skip)
    if a.history:
        hits += scan_history(a.path, site, allow)
    where = a.path + (" and its history" if a.history else "")
    if hits:
        print(f"scan-site-data: {hits} finding(s) in {where}", file=sys.stderr)
        return 1
    print(f"scan-site-data: clean: {where} ({len(site)} site pattern(s))", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.CalledProcessError) as e:   # git missing or failing, a file gone mid-scan: no scan
        die(f"the scan didn't run: {type(e).__name__}: {e}")
