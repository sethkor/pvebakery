#!/bin/bash
# The launch template's idleCheck: exit 0 when nothing would be cut off by a refresh, 1 when busy. Busy means either:
#   - the server has a child process (a session it spawned), or
#   - a transcript or child log was written in the last 60 minutes (a session waiting for its user is still one).
# A server that isn't running has nothing to interrupt: idle.
set -u
home=/data/rc
pid=$(systemctl show -p MainPID --value claude-remote.service 2>/dev/null || echo 0)
if [[ ${pid:-0} != 0 ]] && pgrep -P "$pid" >/dev/null; then
  echo "busy: claude-remote has session processes: $(pgrep -P "$pid" -d ' ')"
  exit 1
fi
recent=$(find "$home/.claude/projects" "$home/.claude/child-logs" -type f -mmin -60 -print -quit 2>/dev/null)
if [[ -n $recent ]]; then
  echo "busy: a session wrote $recent in the last 60 minutes"
  exit 1
fi
exit 0
