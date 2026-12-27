#!/usr/bin/env bash
# Scan a tree, and optionally its git history, for site data before it's published: IPv4/IPv6 addresses (RFC 5737
# and RFC 3849 documentation ranges allowed), MACs, PEM and OpenSSH key material, tokens (Slack, GitHub, 1Password
# service accounts, AWS, Proxmox, JWTs) and the site's own patterns from a denylist file. It reads every file's path and
# content, a binary's bytes and UTF-16 text included.
#
#   tools/scan-site-data.sh [--history] [--denylist FILE]... [--allow FILE]... [PATH]
#
# Keep the site's denylist OUTSIDE the repo (tools/denylist.example shows the format): a list of your hostnames,
# domain and names is itself site data. Exits 1 on any finding, 2 on a usage error or a scan that couldn't run (a bad,
# unreadable or non-UTF-8 list, --history outside a git work tree, git missing or failing), 0 when clean. Python 3
# standard library only.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
exec python3 -I "$here/scan_site_data.py" "$@"
