#!/bin/bash
# The launch template's idleCheck: exit 0 when nothing would be cut off by a refresh, 1 when busy. Busy means either:
#   - a transcript or child log was written in the last 60 minutes (a session waiting for its user is still one), or
#   - a session has a command running: a process under it that started over 5 minutes after the session did.
# The transcripts' folder also holds bridge-pointer.json, which the server appears to go on writing with no session
# active (inferred from refreshes refused hours after the last connection, not documented): it doesn't count.
# A session process alone isn't busy: the server creates one as it starts (--create-session-in-dir, on by default) and
# keeps each one, a claude process, long after its last message, so counting them would never say idle. What a session
# starts with itself (its MCP servers) isn't a command either, hence the 5 minutes: a command begun in a session's
# first 5 minutes that then writes nothing for 60 is missed, and an MCP server started later counts as busy. A
# command detached from its session (`nohup ... &`, its shell gone): missed too, and a refresh ends it.
# A server that isn't running has nothing to interrupt: idle. A read that fails says busy.
set -u
LC_ALL=C   # the names below are cut and cleaned by byte
home=/data/rc
logs=()
for d in "$home/.claude/projects" "$home/.claude/child-logs"; do
  if [[ -e $d ]]; then logs+=("$d"); fi   # not there: nothing written yet
done
recent=""
# One path a line (a newline in a name becomes ?). Any find error is a failure, even after it printed some.
if (( ${#logs[@]} )) && ! recent=$(set -o pipefail
    find "${logs[@]}" -type f ! -name bridge-pointer.json -mmin -60 -print0 | tr '\n\0' '?\n'); then
  echo "busy: can't read the transcripts"
  exit 1
fi
if [[ -n $recent ]]; then
  mapfile -t files <<<"$recent"
  # How many, and the first two names: pvebakery's log keeps 200 characters of this, and a name could hold anything
  names=""
  for f in "${files[@]:0:2}"; do
    f=${f##*/}
    f=${f//[^A-Za-z0-9._-]/?}
    names+="${names:+, }${f:0:60}"
  done
  echo "busy: files written in the last 60 minutes: ${#files[@]} ($names)"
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
