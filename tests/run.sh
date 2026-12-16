#!/usr/bin/env bash
# Every test: Python unittest files (test_*.py) and shell tests (test-*.sh, each exits non-zero on failure). CI
# (ci.yml) runs this in Debian 12 and 13 containers; so can you, from anywhere.
#
#   tests/run.sh [-j N] [FILE ...]     N files at a time (default: one per CPU); FILE: only these test files
#
# Each test_*.py runs in its own python3 process, with ResourceWarning shown always: a file that leaves a file or
# socket open fails, as does one whose tests fail. The CLI's suites are split by test class into files of about the
# same running time, so running the files side by side is the sharding.
#
# Linux is the supported platform. The suites drive pvebakery against tests/stubpve (a stand-in qm, pct, pvesh, zfs,
# ssh and the rest: never a live cluster) and tests/fixtures/, and the code under test runs node-side shell as a node
# would: GNU coreutils and util-linux (stat -c, flock, realpath -m, base64 -d FILE), bash 4.4 or later, zstd and tar,
# tzdata (a test reads a pvebakery.yaml timezone) and ssh-keygen (openssh-client: a container's host key).
# On another system some of those tests fail for that reason alone; run them in a Debian container instead.
#
# Needs python3 (3.11 or later), PyYAML (Debian: python3-yaml) and /usr/bin/sqv (Debian: sqv, which a Proxmox VE 9
# node has). Without either this fails rather than skipping: a run that skipped those tests would look like a pass.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

jobs=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)
if [[ ${1:-} == -j ]]; then
  jobs=$2
  shift 2
fi

if [[ $(uname -s) != Linux ]]; then
  echo "run.sh: $(uname -s) isn't Linux, the supported test platform: failures may be this system's, not the code's" >&2
fi
if ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "run.sh: python3 is $(python3 -I -c 'import sys; print(sys.version.split()[0])'); 3.11 or later needed" >&2
  exit 1
fi
if ! python3 -I -c 'import yaml' 2>/dev/null; then
  echo "run.sh: PyYAML is missing for $(command -v python3) (Debian: apt install python3-yaml); not skipping" >&2
  exit 1
fi
if [[ ! -x /usr/bin/sqv ]]; then   # where pvebakery runs it, as on a Proxmox VE 9 node
  echo "run.sh: /usr/bin/sqv is missing (Debian: apt install sqv): the signed checksum tests need it; not skipping" >&2
  exit 1
fi

if (( $# )); then
  files=("$@")
else
  shopt -s nullglob
  files=("$here"/test_*.py)
  shopt -u nullglob
fi
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT

# One file: its log in $logs/<name>.log, its result in $logs/<name>.rc (non-zero on a failure or a ResourceWarning)
one() {
  local f=$1 name rc=0
  name=$(basename "$f" .py)
  local start=$SECONDS
  PYTHONWARNINGS=always::ResourceWarning python3 -I -m unittest discover -s "$here" -p "$name.py" -v >"$logs/$name.log" 2>&1 ||
    rc=$?
  if grep -q ResourceWarning "$logs/$name.log"; then
    echo "a file or socket left open (ResourceWarning above)" >>"$logs/$name.log"
    rc=1
  fi
  echo "$rc $((SECONDS - start))" >"$logs/$name.rc"
}
export -f one
export here logs

# shellcheck disable=SC2016  # $1 is the inner bash's argument, expanded there
printf '%s\n' "${files[@]}" | xargs -P "$jobs" -I{} bash -c 'one "$1"' _ {}

fails=0
for f in "${files[@]}"; do
  name=$(basename "$f" .py)
  read -r rc secs <"$logs/$name.rc"
  if [[ $rc != 0 ]]; then
    echo "== $name: FAILED (${secs}s)"
    cat "$logs/$name.log"
    fails=$((fails + 1))
  else
    echo "== $name: ok ($(grep -Eo '^Ran [0-9]+ tests?' "$logs/$name.log" | cut -d' ' -f2) tests, ${secs}s)"
  fi
done

shopt -s nullglob
for t in "$here"/test-*.sh; do
  (( $# )) && break   # only the files asked for
  echo "== $(basename "$t")"
  bash "$t" || fails=$((fails + 1))
done
(( fails == 0 )) || { echo "run.sh: $fails test file(s) failed" >&2; exit 1; }
echo "run.sh: every test passed"
