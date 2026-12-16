#!/bin/bash
# The launch template's healthCheck.command: what only a launch makes true. The data volume is mounted and rc's home
# is on it; Anthropic's API answers over HTTPS (any HTTP status will do: it's the connection that's checked); and once
# someone has logged in, the server runs and stays up (not restarting: an expired login or an untrusted directory
# makes it exit at once). Before the first login there's nothing to run, so that alone passes.
set -euo pipefail
mountpoint -q /data
test -d /data/rc/work
curl -sS -o /dev/null --max-time 15 https://api.anthropic.com/
if [[ -e /data/rc/.claude/.credentials.json ]]; then
  sleep 20
  systemctl is-active -q claude-remote.service
  test "$(systemctl show -p NRestarts --value claude-remote.service)" = 0
fi
