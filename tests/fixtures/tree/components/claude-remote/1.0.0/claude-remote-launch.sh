#!/bin/bash
# The launch template's launchCommand, run as root once the data volume is mounted: rc's home, working directory and
# the server's log directory on it (made the first time; each launch sets their owner and mode again, not what's in
# them), then the server (re)started, which its unit's conditions skip until someone has logged in.
set -euo pipefail
install -d -m 0750 -o rc -g rc /data/rc /data/rc/work
install -d -m 0750 -o rc -g rc /data/log
systemctl daemon-reload
systemctl restart claude-remote.service
