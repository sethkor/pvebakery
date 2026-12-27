#!/bin/bash
# The launch template's launchCommand, run as root once the data volume is mounted: rc's home, working directory and
# the server's log directory on it (made the first time; each launch sets the owner and mode of /data, /data/rc and
# /data/log again, not of what's in them), then the server (re)started, which its unit's conditions skip until someone
# has logged in.
# Root touches only what's directly in /data, never below /data/rc: rc can put a symlink there, and root's `install -d`
# would change whatever it points to. So rc makes work itself. /data is made root's own first: an earlier version of
# this script could be led to give it to rc, which the volume keeps, and a link left in it then stops the launch.
set -euo pipefail
data=/data
install -d -m 0755 -o root -g root "$data"
for d in "$data/rc" "$data/log"; do
  if [[ -L $d ]]; then
    echo "claude-remote-launch: $d is a symlink, which this script never makes: look at the volume before using it" >&2
    exit 1
  fi
done
install -d -m 0750 -o rc -g rc "$data/rc" "$data/log"
runuser -u rc -- install -d -m 0750 "$data/rc/work"
systemctl daemon-reload
systemctl restart claude-remote.service
