#!/bin/bash
# The launch template's healthCheck.command: what only a launch makes true, and not what an outside service decides.
# The data volume is mounted and rc's home is on it; and once someone has logged in, the server runs and stays up: one
# run of it, active for 20 s without a restart (an untrusted directory makes it exit at once, so a restart loop never
# gets there). The same run, not a restart count: systemd's NRestarts only goes back to 0 on a manual start, so one
# automatic restart soon after the launch would fail every later try of this check, where this way the next try
# passes once a run lasts. Before the first login there's nothing to run, so that alone passes.
#
# Two causes that are most likely outside this slot pass, and say why on stderr (which pvebakery logs for a passing
# check when the launch template sets healthCheck.logPassing): Anthropic's API not answering (an outage, a firewall),
# as long as this slot can resolve the API's name and has reached its default gateway, and `claude auth status`
# saying nobody is logged in (its JSON: loggedIn false, authMethod none, or a loginExpiresAt that has passed; log in
# again as the README says). Only that answer counts: an exit 1 alone (runuser's own, a CLI crash on the existing
# state, unreadable credentials) or no answer goes on to the server's check. The old slot would most likely fail
# them too, so failing would cost a put-back at every run until they cleared. A slot that can't resolve names, has no
# default route, or whose gateways didn't answer the API try (no neighbour entry confirmed since) fails: that
# is the slot's own network (bridge, MAC, firewall). Its CA bundle still can't be ruled out from here. Each try has
# 60 s for this and the baked check together: 10 s for the API, 5 s for the name, 10 s for the login, 20 s for the
# server.
set -euo pipefail
mountpoint -q /data
test -d /data/rc/work
[[ -e /data/rc/.claude/.credentials.json ]] || exit 0
if ! curl -sS -o /dev/null --max-time 10 https://api.anthropic.com/; then
  if ! timeout 5 getent ahosts api.anthropic.com >/dev/null; then
    echo "claude-remote-check: api.anthropic.com didn't answer, and this slot can't resolve its name" >&2
    exit 1
  fi
  # A default gateway (IPv4 or IPv6, whichever the API try used) that answered just now: its neighbour entry, which
  # that try refreshed, confirmed or being confirmed (no ping in the image). STALE isn't: it may predate the try.
  # || true: the last command's status is the assignment's, so an `ip -6` that fails (a kernel booted with IPv6 off)
  # would end the check under set -e with nothing said; both get it, so neither order matters
  gws=$(ip -4 route show default || true; ip -6 route show default || true)
  gws=$(awk '$2 == "via" {printf "%s%s", sep, $3; sep = " "}' <<<"$gws")
  reached=''
  for gw in $gws; do
    if grep -qE ' (REACHABLE|DELAY|PROBE|PERMANENT)$' <<<"$(ip neigh show "$gw")"; then reached=$gw; break; fi
  done
  if [[ -z $reached ]]; then
    echo "claude-remote-check: api.anthropic.com didn't answer, and no default gateway of this slot" \
      "(${gws:-none}) answered either" >&2
    exit 1
  fi
  echo "claude-remote-check: api.anthropic.com didn't answer in 10 s (its name resolves and the gateway answers)," \
    "so the server wasn't checked" >&2
  exit 0
fi
# Its JSON on stdout whatever it exits (1 when logged out); no answer, or one without these fields, isn't logged out
auth=$(runuser -u rc -- env HOME=/data/rc DISABLE_UPDATES=1 timeout 10 claude auth status --json 2>/dev/null) || true
# Its fields as the CLI prints them, one a line or all on one; a field that isn't there matches nothing
expires=$(grep -oE '"loginExpiresAt": *"[^"]+"' <<<"$auth" || true)   # null (logged out) doesn't match
expires=${expires%\"}
expires=${expires##*\"}
out=''
if grep -qE '"loggedIn": *false|"authMethod": *"none"' <<<"$auth"; then
  out='says nobody is logged in'
# loginExpiresAt: the login's own end, weeks out (read from Claude Code 2.1.353; 17 days out on a login in daily use
# with 2.1.357, so not the hours-long access token's), past which logging in again is needed whatever loggedIn says.
# A slot clock far ahead could pass early here, as a logged-out answer would
elif [[ -n $expires ]] && ends=$(date -d "$expires" +%s 2>/dev/null) && (( ends <= $(date +%s) )); then
  out="says the login ended at $expires"
fi
if [[ -n $out ]]; then
  echo "claude-remote-check: claude auth status $out, so the server wasn't checked: log in again" >&2
  exit 0
fi
unit=claude-remote.service
systemctl is-active -q "$unit"
run=$(systemctl show -p InvocationID --value "$unit")
test -n "$run"
sleep 20
systemctl is-active -q "$unit"
test "$(systemctl show -p InvocationID --value "$unit")" = "$run"
