#!/bin/sh
# pre-push hook for maintainers: a site-data scan before anything leaves the machine.
#
# A branch: scans the checkout's tree, and the messages and diffs of the commits this push adds (those no ref of the
# remote has), against a denylist kept OUTSIDE the repo; a branch that isn't this checkout's HEAD is refused.
# A tag (a signed release tag, CONTRIBUTING.md's Releasing): its commit must already be on the remote's default
# branch (its remote-tracking HEAD, else its main or master; origin's only when the push goes to origin, by name or
# URL), so the commit was scanned when it was pushed; a tag of a tag is refused, and so is any tag from a coding
# agent's session (CLAUDECODE set: releases are the maintainer's). Its name, tagger and message are scanned like a
# commit's; its signature is dropped only when git verifies it, and a tag whose signature doesn't verify is refused.
# Refuses on any finding; deletions pass. The scanner it runs is the one on the local `main` branch, not the
# checkout's, so a branch that weakens tools/ doesn't weaken its own check (before main has the scanner, the
# checkout's is used). The allowlist and the allowed SSH signers come from the local `main` too, so a push that needs
# an entry or a key merged since you last updated it is refused until you update your local `main`.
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
# Empty, not an error, on an unborn HEAD (an orphan branch): then only a tag can pass
head=$(git rev-parse -q --verify HEAD)
# The remote's default branch, for a tag: its remote-tracking HEAD, else its main or master. A push to origin's URL
# reads origin's refs; another remote never does, so a commit on origin but not on that remote isn't taken as scanned
r=$1
if [ "$r" != origin ] && git remote get-url --all --push origin 2>/dev/null | grep -Fqx -- "$2"; then r=origin; fi
def=
for d in "refs/remotes/$r/HEAD" "refs/remotes/$r/main" "refs/remotes/$r/master"; do
  def=$(git rev-parse -q --verify "$d^{commit}") && break
done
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
# main's release keys (.github/allowed_signers), the only SSH keys whose tag signature is taken as one: a branch can't
# add its own. A PGP signature verifies against your own keyring
git show refs/heads/main:.github/allowed_signers >"$tmp/signers" 2>/dev/null || : >"$tmp/signers"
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
  case $rref in
    refs/tags/*)
      if [ -n "${CLAUDECODE:-}" ]; then
        echo "pre-push: $rref: a coding agent's session pushes no tag (releases are the maintainer's)" >&2
        rc=1; continue
      fi
      if [ "$(git cat-file -t "$lsha" 2>/dev/null)" = tag ] &&
          [ "$(git cat-file tag "$lsha" | sed -n '/^$/q; s/^type //p')" != commit ]; then
        echo "pre-push: $rref is a tag of something other than a commit (a tag of a tag?); refused" >&2
        rc=1; continue
      fi
      if [ -z "$def" ] || ! git merge-base --is-ancestor "$lsha^{commit}" "$def" 2>/dev/null; then
        echo "pre-push: $rref isn't on the remote's default branch (${def:-none found}); tag a commit on it" >&2
        rc=1; continue
      fi
      # The pushed name, and an annotated tag's whole object (its own tag name, the tagger's name and email, the
      # message) with only its signature's base64 dropped, which the scan would take for key material; a lightweight
      # tag has only its name. The signature is what git takes it to be, from the last line starting as one does (PGP,
      # X.509 or SSH) to the end, and its base64 is dropped only when its one END line is the object's last and `git
      # verify-tag` verifies it; any other line in it (a PGP armour header such as Comment: or Version:, free text the
      # signature doesn't cover) is still scanned. A tag with such a line that fails either is refused (a key not in
      # main's allowed_signers, a PGP key not in your keyring, text after or between END lines, or a made-up block in
      # an unsigned tag's message) and scanned in full. The BEGIN line is found before NULs are stripped (as for the
      # log), so a NUL can't make a line look like one to the scan
      if ! { rm -rf "$tmp/tag" "$tmp/verify" && mkdir "$tmp/tag"; }; then rc=1; continue; fi
      { printf 'tag %s\n' "${rref#refs/tags/}"
        if [ "$(git cat-file -t "$lsha")" = tag ]; then
          n=$(git cat-file tag "$lsha" |
            grep -a -n -E '^-----BEGIN (PGP SIGNATURE|PGP MESSAGE|SIGNED MESSAGE|SSH SIGNATURE)-----' |
            tail -n 1 | cut -d: -f1)
          if [ -n "$n" ] && { ! git cat-file tag "$lsha" | tr -d '\000' | awk -v n="$n" '
                { l = $0 } NR > n && /^-----END / { e++; at = NR }
                END { exit !(e == 1 && at == NR && l ~ /^-----END [A-Z ]+-----$/) }' ||
              ! git -c gpg.ssh.allowedSignersFile="$tmp/signers" verify-tag "$lsha" >/dev/null 2>"$tmp/verify"; }; then
            echo "pre-push: $rref: its signature doesn't verify (an SSH key in your local main's" \
              ".github/allowed_signers: update main if yours was just added; a PGP key in your keyring) or doesn't" \
              "end the tag; refused, and scanned whole" >&2
            # git's own reason (gpg missing, a key not allowed, an expired one), when verify-tag ran
            if [ -s "$tmp/verify" ]; then
              echo "pre-push: git verify-tag said:" >&2; sed 's/^/  /' "$tmp/verify" >&2
            fi
            rc=1; n=
          fi
          git cat-file tag "$lsha" | tr -d '\000' |
            awk -v n="${n:-0}" '!n || NR < n || (NR > n && !/^[A-Za-z0-9+\/=]*$/ && !/^-----END /)'
        fi
      } >"$tmp/tag/tag.txt" || { rc=1; continue; }
      scan --denylist "$deny" --allow "$tmp/allow" "$tmp/tag" >&2 || rc=1
      continue
      ;;
  esac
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
