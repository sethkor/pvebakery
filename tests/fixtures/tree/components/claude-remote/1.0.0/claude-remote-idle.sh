#!/bin/bash
# The launch template's idleCheck: exit 0 when nothing would be cut off by a refresh, 1 when busy. Busy means either:
#   - a transcript or child log was written in the last 60 minutes (a session waiting for its user is still one), or
#   - a session has a command running: a process under it that started over 5 minutes after the session did.
# A session process alone isn't busy: the server creates one as it starts (--create-session-in-dir, on by default) and
# keeps each one, a claude process, long after its last message, so counting them would never say idle. What a session
# starts with itself (its MCP servers) isn't a command either, hence the 5 minutes: a command begun in a session's
# first 5 minutes that then writes nothing for 60 is missed, and an MCP server started later counts as busy. A
# command detached from its session (`nohup ... &`, its shell gone): missed too, and a refresh ends it.
# A server that isn't running has nothing to interrupt: idle. A read that fails says busy.
set -u
home=/data/rc
logs=()
for d in "$home/.claude/projects" "$home/.claude/child-logs"; do
  if [[ -e $d ]]; then logs+=("$d"); fi   # not there: nothing written yet
done
recent=""
if (( ${#logs[@]} )) && ! recent=$(find "${logs[@]}" -type f -mmin -60 -print -quit); then
  echo "busy: can't read the transcripts"
  exit 1
fi
if [[ -n $recent ]]; then
  echo "busy: a session wrote $recent in the last 60 minutes"
  exit 1
fi
if ! pid=$(systemctl show -p MainPID --value claude-remote.service) || [[ -z $pid ]]; then
  echo "busy: can't ask systemd for the server"
  exit 1
fi
[[ $pid != 0 ]] || exit 0
if ! procs=$(ps -eo pid=,ppid=,etimes=,comm=); then
  echo "busy: can't list the processes"
  exit 1
fi
# The server's children are the sessions; everything below one belongs to it
if ! running=$(awk -v server="$pid" '
  { parent[$1] = $2; age[$1] = $3; name[$1] = $4 }
  END {
    for (p in parent) {
      s = p
      while (s in parent && parent[s] != server) s = parent[s]
      if (s in parent && s != p && age[s] - age[p] > 300) print name[p] "[" p "]"
    }
  }' <<<"$procs"); then
  echo "busy: can't read the process list"
  exit 1
fi
if [[ -n $running ]]; then
  echo "busy: a session is running ${running//$'\n'/ }"
  exit 1
fi
exit 0
