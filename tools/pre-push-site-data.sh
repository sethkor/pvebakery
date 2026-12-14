#!/bin/sh
# pre-push hook for maintainers: a site-data scan before anything leaves the machine.
#
# Scans the checkout's tree, and the messages and diffs of the commits this push adds (those no ref of the remote
# has), against a denylist kept OUTSIDE the repo. Refuses on any finding, or on a ref that isn't this checkout's
# HEAD; branch deletions pass. The scanner it runs is the one on the local `main` branch, not the checkout's, so a
# branch that weakens tools/ doesn't weaken its own check (before main has the scanner, the checkout's is used).
#
# Install, once per clone (hooks aren't versioned, so a new clone or machine needs it again):
#
#   hooks=$(git rev-parse --path-format=absolute --git-common-dir)/hooks-pvebakery
#   mkdir -p "$hooks" && install -m 755 tools/pre-push-site-data.sh "$hooks/pre-push"
#   git config core.hooksPath "$hooks"
#
# Why core.hooksPath and not .git/hooks/pre-push: a tool that (re)installs hooks into every clone's .git/hooks
# would silently replace this scan. With core.hooksPath set, git runs only the hooks in that directory, so copy any
# other hooks you rely on (a pre-commit, say) into it too. Check with `git config core.hooksPath` and
# `ls "$hooks"`. The path is absolute, so linked worktrees use the same hooks.
#
# The denylist: one case-insensitive regex per line (tools/denylist.example shows the format), by default
# ~/.config/pvebakery/denylist, or $PVEBAKERY_DENYLIST. It names your site, so it never goes in this repo.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR
top=$(git rev-parse --show-toplevel) || exit 1
deny=${PVEBAKERY_DENYLIST:-$HOME/.config/pvebakery/denylist}
[ -r "$deny" ] || { echo "pre-push: no denylist at $deny; push refused" >&2; exit 1; }
zero=0000000000000000000000000000000000000000
head=$(git rev-parse HEAD)
tmp=$(mktemp -d) || exit 1
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/commits"
if git show refs/heads/main:tools/scan_site_data.py >"$tmp/scan.py" 2>/dev/null; then
  scan() { python3 -I "$tmp/scan.py" "$@"; }
else
  echo "pre-push: main has no tools/scan_site_data.py yet; using the checkout's" >&2
  scan() { python3 -I "$top/tools/scan_site_data.py" "$@"; }
fi
# main's allowlist (tools/site-data-allow: what is meant to be published, a release key's public half), never the
# branch's being pushed: a branch can't allow its own finding
git show refs/heads/main:tools/site-data-allow >"$tmp/allow" 2>/dev/null || : >"$tmp/allow"
# Attributes from the empty tree (git 2.40+) keep a real binary as "Binary files differ"; older git (Debian 12) gets
# --text, whose raw bytes are why the log's NULs are stripped below
attrs=--attr-source=$(git hash-object -t tree /dev/null)
git "$attrs" version >/dev/null 2>&1 || attrs=
# core.attributesFile=/dev/null: a maintainer's global attributes (*.lock binary) can't hide a patch either
gitlog() {
  if [ -n "$attrs" ]; then git -c core.attributesFile=/dev/null "$attrs" log "$@"
  else git -c core.attributesFile=/dev/null log --text "$@"; fi
}
rc=0
while read -r _lref lsha rref _rsha; do
  [ "$lsha" = "$zero" ] && continue
  [ "$lsha" = "$head" ] || { echo "pre-push: $rref isn't this checkout's HEAD; push from its worktree" >&2; rc=1; continue; }
  # As scan_site_data.py's --history: a .gitattributes can't hide a patch, --cc for a merge's own changes, and the
  # user's git config (color, an external diff, textconv) can't change what's scanned. NULs stripped: the scan
  # would skip a log.txt holding one as binary.
  if ! gitlog -p --cc --no-color --no-ext-diff --no-textconv \
      --format='commit %H%n%an <%ae>%n%cn <%ce>%n%B' "$lsha" --not --remotes="$1" >"$tmp/raw"; then
    rc=1; continue
  fi
  tr -d '\000' <"$tmp/raw" >"$tmp/commits/log.txt" || { rc=1; continue; }
  scan --denylist "$deny" --allow "$tmp/allow" "$top" >&2 || rc=1
  scan --denylist "$deny" --allow "$tmp/allow" "$tmp/commits" >&2 || rc=1
done
[ "$rc" = 0 ] || echo "pre-push: push refused; fix what it says above, then push again" >&2
exit "$rc"
