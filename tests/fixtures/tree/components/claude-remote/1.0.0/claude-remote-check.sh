#!/bin/bash
# The launch template's healthCheck.command: what only a launch makes true, and not what an outside service decides.
# The data volume is mounted and rc's home is on it; and once someone has logged in, the server runs and stays up: one
# run of it, active for 20 s without a restart (an untrusted directory makes it exit at once, so a restart loop never
# gets there). The same run, not a restart count: systemd's NRestarts only goes back to 0 on a manual start, so one
# automatic restart soon after the launch would fail every later try of this check, where this way the next try
# passes once a run lasts. Before the first login there's nothing to run, so that alone passes.
#
# Two causes outside this slot are said on stderr and pass, since the old slot would fail them as well: failing would
# fail the new slot and then the put-back's check on the old one, at every run until they cleared. Anthropic's API not
# answering (an outage, a firewall), and `claude auth status` saying nobody is logged in (exit 1: the login ended;
# log in again as the README says). Any other answer from it goes on to the server's check.
set -euo pipefail
mountpoint -q /data
test -d /data/rc/work
[[ -e /data/rc/.claude/.credentials.json ]] || exit 0
if ! curl -sS -o /dev/null --max-time 15 https://api.anthropic.com/; then
  echo "claude-remote-check: api.anthropic.com didn't answer, so the server isn't checked (not this slot's fault)" >&2
  exit 0
fi
login=0
runuser -u rc -- env HOME=/data/rc DISABLE_UPDATES=1 timeout 15 claude auth status >/dev/null 2>&1 || login=$?
if (( login == 1 )); then
  echo "claude-remote-check: claude auth status says nobody is logged in, so the server isn't checked: log in again" >&2
  exit 0
fi
unit=claude-remote.service
systemctl is-active -q "$unit"
run=$(systemctl show -p InvocationID --value "$unit")
test -n "$run"
sleep 20
systemctl is-active -q "$unit"
test "$(systemctl show -p InvocationID --value "$unit")" = "$run"
