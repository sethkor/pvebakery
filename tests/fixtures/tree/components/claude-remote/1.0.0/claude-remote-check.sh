#!/bin/bash
# The launch template's healthCheck.command: what only a launch makes true, and not what an outside service decides.
# The data volume is mounted and rc's home is on it; and once someone has logged in, the server runs and stays up: one
# run of it, active for 20 s without a restart (an untrusted directory makes it exit at once, so a restart loop never
# gets there). The same run, not a restart count: systemd's NRestarts only goes back to 0 on a manual start, so one
# automatic restart soon after the launch would fail every later try of this check, where this way the next try
# passes once a run lasts. Before the first login there's nothing to run, so that alone passes.
#
# Two causes that are most likely outside this slot pass, and say why on stderr, which pvebakery logs for a passing
# check: Anthropic's API not answering (an outage, a firewall; the slot's own network or CA bundle can't be ruled out
# from here), and `claude auth status` saying nobody is logged in (exit 1: the login ended; log in again as the README
# says). The old slot would most likely fail them too, so failing would cost a put-back at every run until they
# cleared. Any other answer from `claude auth status` goes on to the server's check. Each try has 60 s for this and
# the baked check together: 10 s for the API, 10 s for the login, 20 s for the server.
set -euo pipefail
mountpoint -q /data
test -d /data/rc/work
[[ -e /data/rc/.claude/.credentials.json ]] || exit 0
if ! curl -sS -o /dev/null --max-time 10 https://api.anthropic.com/; then
  echo "claude-remote-check: api.anthropic.com didn't answer in 10 s, so the server wasn't checked" >&2
  exit 0
fi
login=0
runuser -u rc -- env HOME=/data/rc DISABLE_UPDATES=1 timeout 10 claude auth status >/dev/null 2>&1 || login=$?
if (( login == 1 )); then
  echo "claude-remote-check: nobody is logged in (claude auth status), so the server wasn't checked: log in again" >&2
  exit 0
fi
unit=claude-remote.service
systemctl is-active -q "$unit"
run=$(systemctl show -p InvocationID --value "$unit")
test -n "$run"
sleep 20
systemctl is-active -q "$unit"
test "$(systemctl show -p InvocationID --value "$unit")" = "$run"
