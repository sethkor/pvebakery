#!/bin/bash
# The launch template's healthCheck.command: what only a launch makes true. The data volume is mounted and rc's home
# is on it; Anthropic's API answers over HTTPS (any HTTP status will do: it's the connection that's checked); and once
# someone has logged in, the server runs and stays up: one run of it, active for 20 s without a restart (an expired
# login or an untrusted directory makes it exit at once, so a restart loop never gets there). The same run, not a
# restart count: systemd's NRestarts only goes back to 0 on a manual start, so one automatic restart soon after the
# launch (a slow network, say) would fail every later try of this check, where this way the next try passes once a
# run lasts. Before the first login there's nothing to run, so that alone passes.
set -euo pipefail
mountpoint -q /data
test -d /data/rc/work
curl -sS -o /dev/null --max-time 15 https://api.anthropic.com/
if [[ -e /data/rc/.claude/.credentials.json ]]; then
  unit=claude-remote.service
  systemctl is-active -q "$unit"
  run=$(systemctl show -p InvocationID --value "$unit")
  test -n "$run"
  sleep 20
  systemctl is-active -q "$unit"
  test "$(systemctl show -p InvocationID --value "$unit")" = "$run"
fi
