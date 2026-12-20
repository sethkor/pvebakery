#!/usr/bin/env bash
# `awstoe validate` (AWS's own AWSTOE document validator) on every component of every example tree and of the test
# tree, so components stay true AWSTOE documents, plus one document it must refuse. Runs in CI (its own job,
# ci.yml) or wherever AWSTOE names a binary you already trust; elsewhere it says it skipped and passes.
#
# The binary is closed source: it never runs in a build instance or as root, so a bad release could at most lie
# about validity. It is pinned, not whatever latest/ holds today: the S3 object versions of latest/'s files (the
# bucket is versioned; a version never changes) and the binary's sha256, and its
# signature is checked against AWS's key (tests/fixtures/awstoe-key.gpg, binary, with the fingerprint FPR below, from
# AWS's "Verify the signature of the AWSTOE installation download" page) before it runs. To move to a newer release:
# `curl -sI $BASE/awstoe` and `$BASE/awstoe.sig` give each one's x-amz-version-id; download that awstoe, take its
# sha256, and let this script check the signature. A version stops being served once AWS replaces it (the earlier
# pin answered 403 after AWS's release of 2026-12-15): then this job fails on its download until it's moved on.
set -euo pipefail
cd "$(dirname "$0")/.."
FPR=F6DDE01C869FD63915E55742DEBDC156F5AEBC52
BASE=https://awstoe-us-east-1.s3.us-east-1.amazonaws.com/latest/linux/amd64
AWSTOE_VERSION=D_9RAAv_sp41MWETtCdgN6VBGHHE4cEZ
SIG_VERSION=M_tM2wWKzlcPkVw46KPh4OeWdEkDT60Y
SHA256=65f256b2887c8198e87b220929a5593d126e07708036a7ed3554c681dbf9aeb0

bin=${AWSTOE:-}
if [[ -z $bin ]]; then
  if [[ ${GITHUB_ACTIONS:-} != true ]]; then
    echo "awstoe-validate: skipped: CI only (set AWSTOE=/path/to/awstoe to run it here)"
    exit 0
  fi
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  curl -fsS --retry 3 -o "$work/awstoe" "$BASE/awstoe?versionId=$AWSTOE_VERSION"
  curl -fsS --retry 3 -o "$work/awstoe.sig" "$BASE/awstoe.sig?versionId=$SIG_VERSION"
  got=$(sha256sum "$work/awstoe" | cut -d' ' -f1)
  if [[ $got != "$SHA256" ]]; then
    echo "awstoe: sha256 $got isn't the pinned $SHA256; not running it" >&2
    exit 1
  fi
  echo "awstoe: sha256 $got, as pinned"
  export GNUPGHOME=$work/gnupg
  mkdir -m 700 "$GNUPGHOME"
  gpg -q --import tests/fixtures/awstoe-key.gpg
  # VALIDSIG names the key that made the signature: it must be AWS's, whatever else is in the keyring.
  status=$(gpg --status-fd 1 --verify "$work/awstoe.sig" "$work/awstoe" 2>/dev/null) || true
  if ! grep -q "^\[GNUPG:\] VALIDSIG $FPR " <<<"$status"; then
    echo "awstoe: signature check failed; not running it" >&2
    exit 1
  fi
  echo "awstoe: signature by $FPR checked"
  chmod +x "$work/awstoe"
  bin=$work/awstoe
fi

rc=0
shopt -s nullglob
docs=(examples/*/components/*/*.yml tests/fixtures/tree/components/*/*.yml)
(( ${#docs[@]} )) || { echo "awstoe-validate: no component documents found" >&2; exit 1; }
for doc in "${docs[@]}"; do
  if out=$("$bin" validate --documents "$doc" 2>&1); then
    echo "   $doc: valid"
  else
    echo "   $doc: INVALID"
    printf '%s\n' "$out" | sed 's/^/     /'
    rc=1
  fi
done
# A document awstoe must refuse, so a pass above isn't a validator that accepts anything. It has to be refused for
# the missing step type, not for a wrong path, a changed flag or a crash.
bad=tests/fixtures/awstoe-invalid.yml
[[ -f $bad ]] || { echo "   $bad: missing"; exit 1; }
if out=$("$bin" validate --documents "$bad" 2>&1); then
  echo "   $bad: accepted, but it has a step without a step type"
  rc=1
elif grep -qi "action" <<<"$out"; then
  echo "   $bad: refused for the missing step type, as it should be"
else
  echo "   $bad: refused, but not for the missing step type:"
  printf '%s\n' "$out" | sed 's/^/     /'
  rc=1
fi
exit "$rc"
