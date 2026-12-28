#!/usr/bin/env bash
# `awstoe validate` (AWS's own AWSTOE document validator) on every component of every example tree and of the test
# tree, so components stay true AWSTOE documents, plus one document it must refuse. Runs in CI (its own job,
# ci.yml) or wherever AWSTOE names a binary you already trust; elsewhere it says it skipped and passes.
#
# The binary is closed source: it never runs in a build instance or as root, so a bad release could at most lie about
# validity. It is pinned while AWS serves that version, not whatever latest/ holds: the S3 object versions of latest/'s
# files (the bucket is versioned; a version never changes) and the binary's sha256, and its signature is checked
# against AWS's key (tests/fixtures/awstoe-key.gpg, binary, with the fingerprint FPR below, from AWS's "Verify the
# signature of the AWSTOE installation download" page) before it runs. To move to a newer release: `curl -sI
# $BASE/awstoe` and `$BASE/awstoe.sig` give each one's x-amz-version-id; download that awstoe, take its sha256, let
# this script check the signature, and see that the job's log says "as pinned" (a mistyped version falls back to
# latest/ too, below). A version stops being served once AWS replaces it (the earlier pin answered 403 after AWS's
# release of 2026-12-15). Then (403 or 404 for either file) both files come from latest/ instead, so a required check
# doesn't fail every PR: the binary runs only if AWS's signature on it checks out, its sha256 is printed, not compared,
# and a warning says to move the pin. A run for a push (ci.yml: main's own, after a merge) then fails once everything is
# checked, so a stale pin shows as main's red CI and stops no pull request or release. Any other failed download, a
# pinned file with another sha256 and a bad signature still fail.
set -euo pipefail
cd "$(dirname "$0")/.."
FPR=F6DDE01C869FD63915E55742DEBDC156F5AEBC52
BASE=https://awstoe-us-east-1.s3.us-east-1.amazonaws.com/latest/linux/amd64
AWSTOE_VERSION=D_9RAAv_sp41MWETtCdgN6VBGHHE4cEZ
SIG_VERSION=M_tM2wWKzlcPkVw46KPh4OeWdEkDT60Y
SHA256=65f256b2887c8198e87b220929a5593d126e07708036a7ed3554c681dbf9aeb0

bin=${AWSTOE:-}
stale=
if [[ -z $bin ]]; then
  if [[ ${GITHUB_ACTIONS:-} != true ]]; then
    echo "awstoe-validate: skipped: CI only (set AWSTOE=/path/to/awstoe to run it here)"
    exit 0
  fi
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  # get FILE URL: FILE downloaded. Returns 1 if S3 doesn't serve it (403 or 404); any other failure ends the script.
  get() {
    local code
    code=$(curl -sS --retry 3 -o "$1" -w '%{http_code}' "$2") || { echo "awstoe: $2: download failed" >&2; exit 1; }
    case $code in
      200) ;;
      403|404) echo "awstoe: $2: HTTP $code"; return 1;;
      *) echo "awstoe: $2: HTTP $code" >&2; exit 1;;
    esac
  }
  if get "$work/awstoe" "$BASE/awstoe?versionId=$AWSTOE_VERSION" &&
     get "$work/awstoe.sig" "$BASE/awstoe.sig?versionId=$SIG_VERSION"; then
    got=$(sha256sum "$work/awstoe" | cut -d' ' -f1)
    if [[ $got != "$SHA256" ]]; then
      echo "awstoe: sha256 $got isn't the pinned $SHA256; not running it" >&2
      exit 1
    fi
    echo "awstoe: sha256 $got, as pinned"
  else   # both from latest/: a signature fits only its own release's binary
    if ! get "$work/awstoe" "$BASE/awstoe" || ! get "$work/awstoe.sig" "$BASE/awstoe.sig"; then
      echo "awstoe: neither the pinned version nor latest/ is served" >&2
      exit 1
    fi
    stale=1
    got=$(sha256sum "$work/awstoe" | cut -d' ' -f1)
    echo "::warning file=tests/awstoe-validate.sh::AWS no longer serves the pinned awstoe; using latest/ (sha256" \
         "$got) if AWS's signature on it checks out. Move the pin: this file's header says how"
  fi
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
docs=(examples/*/components/*/*.yml examples/requests/*/components/*/*.yml tests/fixtures/tree/components/*/*.yml)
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
if [[ -n $stale && ${GITHUB_EVENT_NAME:-} == push ]]; then
  echo "::error file=tests/awstoe-validate.sh::the pinned awstoe is gone: move the pin (this file's header says how)." \
       "Only a push's run fails for this, never a pull request's or a release's"
  rc=1
fi
exit "$rc"
