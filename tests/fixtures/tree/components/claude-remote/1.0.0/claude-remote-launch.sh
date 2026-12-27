#!/bin/bash
# The launch template's launchCommand, run as root once the data volume is mounted: rc's home, working directory and
# the server's log directory on it (made the first time; each launch sets the owner and mode of /data/rc and /data/log
# again, not of what's in them), then the server (re)started, which its unit's conditions skip until someone
# has logged in.
# Root touches only what's directly in /data, never below /data/rc: rc can put a symlink there, and root's `install -d`
# would change whatever it points to. So rc makes work itself. An earlier version of this script could be led to give rc
# /data too, which the volume keeps: then, or with a link in it, the launch stops, for someone to look at the volume.
set -euo pipefail
data=/data
stop() { echo "claude-remote-launch: $1: look at the volume before using it" >&2; exit 1; }
[[ $(stat -c %u "$data") == 0 ]] || stop "$data isn't root's"
chmod 0755 "$data"   # no more than root may write there, whatever an ACL says
for d in "$data/rc" "$data/log"; do
  if [[ -L $d ]]; then stop "$d is a symlink"; fi
done
install -d -m 0750 -o rc -g rc "$data/rc" "$data/log"
runuser -u rc -- install -d -m 0750 "$data/rc/work"
systemctl daemon-reload
systemctl restart claude-remote.service
