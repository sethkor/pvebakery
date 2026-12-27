#!/usr/bin/env bash
# Refuses a version tag pvebakery mustn't release (release.yml runs main's copy of this before it builds anything;
# a consumer may have pinned a release within minutes, so a wrong one is costly to take back):
#
#   tools/verify-release-tag.sh TAG [ALLOWED_SIGNERS] [MAIN]
#
# TAG must be vX.Y.Z (not v0.0.0, which means unreleased), match the VERSION file in its commit, be an annotated tag
# made under that name and signed (git tag -s, an SSH key) by a key in ALLOWED_SIGNERS (default .github/allowed_signers:
# ssh-keygen's format, one "<principal> namespaces="git" <key>" per line), and point at a commit on MAIN's first-parent
# history (default origin/main: merged through a PR, not a commit only on a branch). A PGP or X.509 signature is refused
# whoever made it: git would check those against the caller's own keyring. Run it in a clone that has the tag and MAIN.
#
# This catches a release tagged by mistake. It is not what a consumer trusts: whoever can merge to main can change
# ALLOWED_SIGNERS, and whoever can push a branch can release from a workflow of its own that skips this (its provenance
# then fails the pinned check in docs/install.md), so a consumer checks the signature against a copy of the key it
# keeps itself.
set -euo pipefail
tag=${1:?usage: verify-release-tag.sh TAG [ALLOWED_SIGNERS] [MAIN]}
signers=${2:-.github/allowed_signers}
main=${3:-origin/main}
die() { echo "verify-release-tag: $tag: $*" >&2; exit 1; }

[[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "isn't vX.Y.Z"
[[ $tag != v0.0.0 ]] || die "0.0.0 means unreleased: set VERSION first"
[[ $(git cat-file -t "refs/tags/$tag" 2>/dev/null) == tag ]] || die "isn't an annotated tag (a signed tag is one)"
# The signature covers the name inside the tag object; the ref it was pushed as can be any other
name=$(git cat-file tag "refs/tags/$tag" | sed -n '1,/^$/s/^tag //p')
[[ $name == "$tag" ]] || die "was signed as $name: tag it under its own name"
commit=$(git rev-parse --verify -q "refs/tags/$tag^{commit}") || die "doesn't point at a commit"
version=$(git show "$commit:VERSION" 2>/dev/null) || die "its commit has no VERSION file"
[[ v$version == "$tag" ]] || die "its VERSION says $version"
grep -Eqs '^[^#[:space:]]' "$signers" || die "no allowed signer in $signers"
signers=$(cd "$(dirname "$signers")" && pwd)/$(basename "$signers")   # git reads a relative path from elsewhere
# Only an SSH signature can pass: `false` stands in for the PGP and X.509 programs, whose keys aren't in the file
git -c gpg.ssh.allowedSignersFile="$signers" -c gpg.program=false -c gpg.openpgp.program=false \
  -c gpg.x509.program=false verify-tag "refs/tags/$tag" ||
  die "isn't signed by a key in $signers (an SSH signature; git verify-tag's reason, if any, is above)"
git rev-parse --verify -q "$main^{commit}" >/dev/null || die "no $main to check it against"
git rev-list --first-parent "$main" | grep -Fx "$commit" >/dev/null ||
  die "its commit ${commit:0:12} isn't on $main's first-parent history (merge it through a PR, then tag the merge)"
echo "verify-release-tag: $tag: signed by an allowed key, VERSION $version, ${commit:0:12} on $main"
