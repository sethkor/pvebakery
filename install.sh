#!/usr/bin/env bash
# Install this pvebakery release on a Proxmox VE node, as root, from the unpacked release tarball:
#
#   tar -xzf pvebakery-vX.Y.Z.tar.gz && cd pvebakery-vX.Y.Z && ./install.sh [--all-nodes | --this-node] [--with-op]
#   /usr/local/lib/pvebakery/current/install.sh --rollback [X.Y.Z] [--all-nodes | --this-node]
#   /usr/local/lib/pvebakery/current/install.sh --uninstall [--all-nodes | --this-node]
#
# Run it on one node: it then offers the release to the cluster's other nodes (step 5). Every node needs it (the
# runner can move; every node runs the timers, and all but the runner exit quietly). Running it again, or a newer
# release's, upgrades in place. What it does:
#   1. Checks this is a Proxmox VE node with python3 3.11 or later, and installs Debian's python3-yaml if it's missing
#      (pvebakery's only dependency), and sqv (which Proxmox VE 9 has: it checks the parents' signed checksum files).
#   2. Copies the release to /usr/local/lib/pvebakery/<version>, then writes the systemd units from it (`pvebakery
#      units`, named for the site config's naming.unit_prefix) into /etc/systemd/system; if they can't be written,
#      it stops there with nothing switched. Then it points /usr/local/lib/pvebakery/current at the release and
#      /usr/local/sbin/pvebakery at current/bin/pvebakery (a rename each, so a command never sees half of one).
#   3. Reloads systemd and enables the daily and weekly-summary timers. Until there's a first site config they exit
#      quietly, but fail if there's pvebakery state and no config: it's lost (docs/config.md). The config is
#      $PVEBAKERY_CONFIG, else /etc/pve/pvebakery/pvebakery.yaml, else the per-node /etc/pvebakery/pvebakery.yaml
#      older releases used. With one, they exit quietly on every node that isn't the runner. So install.sh needn't run
#      again once it's written, unless the units carry something from it: a config kept elsewhere ($PVEBAKERY_CONFIG,
#      which must then be there on every node), naming.unit_prefix, timezone, jobs.max_minutes or jobs.max_builds. The
#      config the search finds isn't named in the units: they find it as pvebakery does, so it can move to /etc/pve
#      without installing again.
#      Timers pvebakery wrote under another naming.unit_prefix are disabled when this run read a site config,
#      so two daily runs never start. While /etc/pve isn't mounted (pve-cluster down), pvebakery stops with an error
#      rather than search on (docs/config.md, "Where it lives"): the timers' runs fail, and so does this script, at
#      `pvebakery units`.
#   4. Installs the reference secret-source wrappers (docs/secret-sources.md) into /usr/local/sbin, without their
#      suffix: pvebakery-op, pvebakery-op-check and pvebakery-aws, root's, mode 0755. A file there is replaced only
#      when pvebakery wrote it: the copy this script last wrote (its sha256 in /usr/local/lib/pvebakery/
#      secret-source-wrappers.sha256), or one byte for byte the same as a wrapper an installed release ships (a copy
#      made by hand as the docs said before). Anything else there (a wrapper of your own, a changed copy, a link) is
#      left alone and named. The provider CLIs aren't installed: they're third-party binaries that run as root.
#   5. With --with-op: 1Password's op CLI from 1Password's apt repository, as its install guide sets it up: the
#      signing key from downloads.1password.com, refused unless its fingerprint is the one pinned below (the one
#      1Password publishes), for apt's signed-by and debsig's keyring; the debsig policy; the repository for this
#      node's architecture (amd64 or arm64); then apt-get install 1password-cli. If it fails, the release is still
#      installed and the other nodes are still offered; the exit is 1. AWS's CLI and aws_signing_helper stay a
#      manual install (docs/secret-sources.md).
#   6. Prints what's left: the site config (docs/config.md; examples/pvebakery.yaml is a full one), the tree, a secret
#      source's CLI and credential (`pvebakery secret-source set-credential` and `check`), and `pvebakery storage` on
#      the runner.
#   7. Unless --this-node: `pvebakery install-nodes` lists the cluster's other nodes and their releases, and installs
#      this one, over the cluster's root SSH, on each online node with none or an older one: after asking, or on
#      every one with --all-nodes. With --with-op, the nodes on this release are offered too, and each runs step 5.
#      With no terminal and no --all-nodes it asks nothing and installs on none of them. The exit is 1 if any node
#      failed, or if the other nodes couldn't be read (installed here all the same).
# Every installed release carries this script: /usr/local/lib/pvebakery/current/install.sh --this-node runs it again
# on a node that never had the tarball unpacked.
# --rollback [X.Y.Z] goes back to an older release still in /usr/local/lib/pvebakery (default: the newest one older
# than current): it runs that release's own install.sh --this-node from there, with the site config the units name
# ($PVEBAKERY_CONFIG, if set, instead), so its units, links and wrappers are back; nothing is removed but what that
# install.sh prunes, and the release rolled back from stays. Then, unless --this-node, `pvebakery install-nodes
# --rollback X.Y.Z` offers it to the other nodes on a newer release, as step 7 does. Naming the release this node
# runs already runs its install.sh again (finishing a rollback that stopped partway), then offers it to the others.
# --uninstall removes pvebakery's own files: first, unless --this-node, on the other nodes (`pvebakery install-nodes
# --uninstall`: each runs its own install.sh --uninstall --this-node, after asking as step 7 does), then here: the
# timers disabled, every unit pvebakery wrote (any naming.unit_prefix), /usr/local/sbin/pvebakery, the wrappers step
# 4 wrote (as step 4 tells them), and /usr/local/lib/pvebakery. It refuses while a pvebakery process runs here (the
# prune's scan below), and looks again once the timers are disabled. It keeps the site config, the tree, everything
# in /etc/pve/priv/pvebakery, the datasets, the Proxmox storage, images, guests, and op and its apt repository.
# It never writes a site config, a tree or anything under the image storage, and keeps the two newest releases, and
# any older one current pointed at, the units ran or a pvebakery process root runs was started from; while one runs
# through current or /usr/local/sbin/pvebakery, none is removed.
#
# One at a time on a node: it holds a lock (/run/pvebakery-install.lock) while it changes this node, waits up to 4
# minutes for another's, and lets go before it offers the other nodes anything.
#
# DESTDIR=DIR installs under DIR instead of / and skips the package check, systemd and the other nodes (the tests use
# it; there $PVEBAKERY_SYSTEMCTL, when it's set, stands in for systemctl, $PVEBAKERY_PROC, when it's set, for /proc,
# $PVEBAKERY_LOCK_WAIT, when it's set, for the 240 seconds the lock is waited for, and --with-op writes under DIR with
# the downloads, apt-get and dpkg its PATH gives, and $PVEBAKERY_OP_KEY_FPR in place of the pinned fingerprint).
set -euo pipefail

# Physical: run as current/install.sh, it's still this release's after a rollback points current at another one
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
root=${DESTDIR:-}
die() { echo "install.sh: $*" >&2; exit 1; }
sha() { sha256sum < "$1" | cut -d' ' -f1; }
nodes=()   # install-nodes' options; --this-node: none of it
with_op='' rollback='' to='' uninstall=''
usage="usage: install.sh [--all-nodes | --this-node] [--with-op]
       install.sh --rollback [X.Y.Z] [--all-nodes | --this-node]
       install.sh --uninstall [--all-nodes | --this-node]"
for arg; do
  case $arg in
    --all-nodes) [[ ${nodes[*]} != none ]] || die "--all-nodes or --this-node, not both"; nodes=(--all-nodes) ;;
    --this-node) [[ ${nodes[*]} != --all-nodes ]] || die "--all-nodes or --this-node, not both"; nodes=(none) ;;
    --with-op) with_op=y ;;
    --rollback) rollback=y ;;
    --uninstall) uninstall=y ;;
    *) [[ -n $rollback && -z $to && $arg =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "$usage"; to=$arg ;;
  esac
done
[[ -z $rollback || -z $with_op ]] || die "--with-op doesn't go with --rollback"
[[ -z $uninstall || -z $rollback$with_op ]] || die "--uninstall goes with neither --rollback nor --with-op"
# systemd: skipped under DESTDIR unless the tests give a stand-in
systemctl=systemctl
[[ -z $root ]] || systemctl=${PVEBAKERY_SYSTEMCTL:-}
sd() { "$systemctl" "$@" 9>&-; }   # without the lock below, as apt-get: nothing they leave running may keep it

# One install.sh at a time changes this node: the lock is file descriptor 9 of this shell, let go when it ends however
# it ends. In /run, root's alone. Not held while the other nodes are offered anything: that waits for answers, and two
# nodes' install.sh would wait for each other. --rollback holds it while its child, the older release's install.sh,
# runs, so that one doesn't take it: PVEBAKERY_INSTALL_LOCKED names the parent that has it.
lock() {
  local f=$root/run/pvebakery-install.lock wait=240   # below install-nodes' own limits for a node (5 minutes or more)
  [[ ${PVEBAKERY_INSTALL_LOCKED:-} != "$PPID" ]] || return 0
  [[ -z $root ]] || { mkdir -p "$root/run"; wait=${PVEBAKERY_LOCK_WAIT:-$wait}; }
  { exec 9>>"$f"; } || die "$f can't be opened: nothing changed on this node"
  flock -n 9 && return 0
  echo "install.sh: another install.sh runs on this node: waiting for it"
  flock -w "$wait" 9 || die "another install.sh still runs on this node after $wait s: run this again once it's done;" \
    "nothing changed on this node"
}
unlock() { exec 9>&-; }

version=$(cat "$here/VERSION" 2>/dev/null) || die "no VERSION beside install.sh: run it from the unpacked release"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "VERSION says '$version', not X.Y.Z"
[[ -f $here/bin/pvebakery && -d $here/lib/pvebakery ]] || die "no bin/pvebakery or lib/pvebakery beside install.sh"

if [[ -z $root ]]; then
  [[ $(id -u) == 0 ]] || die "run it as root"
  [[ -x /usr/bin/pvesh ]] || die "no /usr/bin/pvesh: this isn't a Proxmox VE node"
  # /usr/bin/python3, as the units run it, and -I: no yaml.py from the directory this was run in, as root
  /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "/usr/bin/python3 is older than 3.11"
fi
if [[ -z $uninstall ]]; then   # --uninstall takes it once the other nodes are done
  lock
  # Run from an installed release (current/install.sh), it may have been removed while this waited
  [[ -f $here/VERSION && -f $here/bin/pvebakery && -d $here/lib/pvebakery ]] ||
    die "$here is gone, removed by the install.sh this waited for: nothing changed on this node"
fi
if [[ -z $root && -z $uninstall ]]; then
  if ! /usr/bin/python3 -I -c 'import yaml' 2>/dev/null; then
    echo "install.sh: installing python3-yaml"
    apt-get install -y -q python3-yaml 9>&-
  fi
  # sqv checks the Ubuntu, AlmaLinux and Rocky Linux parents' signed checksum files; Proxmox VE 9 has it (apt and pveam
  # use it)
  if [[ ! -x /usr/bin/sqv ]]; then
    echo "install.sh: installing sqv"
    apt-get install -y -q sqv 9>&-
  fi
fi

lib=$root/usr/local/lib/pvebakery
units=$root/etc/systemd/system

# The releases running pvebakery processes were started from, from their command lines: a long job started by units
# that named an older release (A, while B and then C are installed) runs from it. One started through current or
# /usr/local/sbin/pvebakery doesn't say which release it runs from: then none is pruned this time. Only root's
# processes count, and only the program they run: argv[0], or for a python interpreter its script argument (an
# editor open on the entry, or a guest's process that isn't root on the host, doesn't stop the prune). A relative
# path (cd …/current && bin/pvebakery run x) is read from the process's working directory: pvebakery never changes it.
# Sets running (their releases), unsure (pids whose release isn't known) and pids (every one: --uninstall).
scan_procs() {
  local proc=/proc c pid uid k v argv prog i g cmdlines=()
  [[ -z $root ]] || proc=${PVEBAKERY_PROC:-}   # the tests' stand-in; none: no process is looked at
  running='' unsure='' pids=''
  [[ -z $proc ]] || cmdlines=("$proc"/[0-9]*/cmdline)
  for c in "${cmdlines[@]}"; do
    pid=${c%/cmdline} pid=${pid##*/} uid=''
    { while read -r k v _; do [[ $k == Uid: ]] && { uid=$v; break; }; done < "$proc/$pid/status"; } 2>/dev/null ||
      continue   # gone since the glob (set -e would end the install here)
    [[ $uid == 0 ]] || continue   # not root's
    argv=()
    { mapfile -t -d '' argv < "$c"; } 2>/dev/null || continue
    prog=${argv[0]-}
    if [[ ${prog##*/} == python || ${prog##*/} == python3* ]]; then   # its script: the first non-option argument
      prog='' i=1
      while (( i < ${#argv[@]} )); do
        case ${argv[i]} in
          -c|-m|-) break ;;                       # no script file
          --check-hash-based-pycs) i=$((i + 2)) ;;  # a long option with a separate value
          --*) i=$((i + 1)) ;;
          # A group of short options (-I, -IW ignore, -Xdev): Python takes its first W or X as an option with a value:
          # the rest of the group, or the next argument when nothing follows it (-Xa=X and -IXdev take one argument).
          # A c or m inside a group (-Ic) isn't parsed: the misread names a script that isn't one, which only keeps
          # releases (or, through /usr/local/sbin, holds the prune), never removes one
          -*) g=${argv[i]#-} g=${g%%[WX]*}
            if [[ $g != "${argv[i]#-}" && ${argv[i]} == "-$g"[WX] ]]; then i=$((i + 2)); else i=$((i + 1)); fi ;;
          *) prog=${argv[i]}; break ;;
        esac
      done
    fi
    if [[ $prog != /* && ${prog##*/} == pvebakery ]]; then
      prog=$(readlink "$proc/$pid/cwd" 2>/dev/null)/$prog || continue   # gone since the glob
      prog=$(realpath -ms -- "$prog")   # by name only: the working directory has no links in it, and .. goes
    fi
    case $prog in
      */usr/local/lib/pvebakery/*/bin/pvebakery) v=${prog##*/usr/local/lib/pvebakery/} v=${v%%/*} pids+=" $pid"
        if [[ $v =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then running+=" $v"; else unsure+=" $pid"; fi ;;
      */usr/local/sbin/pvebakery) unsure+=" $pid" pids+=" $pid" ;;
    esac
  done
}

# --uninstall (docs/install.md, "Uninstalling"): pvebakery's own files on this node, after the other nodes (offered as
# an install offers them, from this release's code, while it's still here). Never the site config, the tree, the
# state, secrets and credentials in /etc/pve/priv/pvebakery, the datasets, the Proxmox storage, images or guests
if [[ -n $uninstall ]]; then
  scan_procs
  [[ -z $pids ]] || die "pvebakery runs on this node (pid$pids): run it again once that's done; nothing removed"
  others_failed=''
  if [[ ${nodes[*]} == none ]]; then
    :
  elif [[ -n $root ]]; then
    echo "install.sh: under DESTDIR, not offered to the other nodes: $here/bin/pvebakery install-nodes --uninstall"
  else
    /usr/bin/python3 -I "$here/bin/pvebakery" install-nodes --uninstall "${nodes[@]}" || others_failed=y
    echo
  fi
  lock
  # The units pvebakery wrote, whatever naming.unit_prefix named them (its header, as `units` checks it): the timers
  # disabled first, so no run starts while the files go
  unit_files=()
  for u in "$units"/*.service "$units"/*.timer; do
    [[ -f $u && ! -L $u ]] && grep -q '^# Written by .pvebakery units.' < <(head -c 64 "$u") && unit_files+=("$u")
  done
  if [[ -n $systemctl ]]; then
    for u in "${unit_files[@]}"; do
      [[ $u != *.timer ]] || sd disable --now "${u##*/}" ||
        die "${u##*/} couldn't be disabled (above): nothing removed (any timer before it is disabled); run it" \
          "again once it can be"
    done
  fi
  scan_procs   # one a timer started since the first look
  [[ -z $pids ]] || die "a pvebakery run started (pid$pids), with the timers now disabled: run it again once it's" \
    "done; nothing removed"
  removed=() untouched=()
  if (( ${#unit_files[@]} )); then
    rm -f "${unit_files[@]}"
    removed+=("${unit_files[@]##*/}")
    [[ -z $systemctl ]] || sd daemon-reload
  fi
  link=$root/usr/local/sbin/pvebakery
  if [[ -L $link && $(readlink "$link") == ../lib/pvebakery/current/bin/pvebakery ]]; then
    rm -f "$link"; removed+=(/usr/local/sbin/pvebakery)
  elif [[ -e $link || -L $link ]]; then
    untouched+=("/usr/local/sbin/pvebakery (not the link install.sh makes)")
  fi
  # The secret-source wrappers: only a copy pvebakery wrote (the sha256 recorded, or one an installed release
  # ships), as an install replaces them
  recorded=$(cat "$lib/secret-source-wrappers.sha256" 2>/dev/null || true)
  for name in pvebakery-op pvebakery-op-check pvebakery-aws; do
    w=$root/usr/local/sbin/$name ours_w=''
    [[ -e $w || -L $w ]] || continue
    if [[ -f $w && ! -L $w ]]; then
      have=$(sha "$w")
      if grep -qxF "$name $have" <<<"$recorded"; then
        ours_w=y
      else
        for shipped in "$lib"/*/examples/secret-sources/"$name".*; do
          [[ -f $shipped && $(sha "$shipped") == "$have" ]] && { ours_w=y; break; }
        done
      fi
    fi
    if [[ -n $ours_w ]]; then
      rm -f "$w"; removed+=("/usr/local/sbin/$name")
    else
      untouched+=("/usr/local/sbin/$name (not one pvebakery wrote, or changed)")
    fi
  done
  if [[ -e $lib || -L $lib ]]; then
    rm -rf "${lib:?}"; removed+=(/usr/local/lib/pvebakery)
  fi
  if (( ${#removed[@]} )); then
    echo "install.sh: removed: ${removed[*]}"
  else
    echo "install.sh: pvebakery isn't installed on this node: nothing to remove"
  fi
  for k in "${untouched[@]}"; do echo "install.sh: left alone: $k"; done
  echo "install.sh: kept: the site config, the tree, /etc/pve/priv/pvebakery (state, secrets, credentials), the" \
    "datasets, the Proxmox storage, images and guests, and op and 1Password's apt repository if --with-op installed" \
    "them (docs/install.md, \"Uninstalling\")"
  [[ -z $others_failed ]] || exit 1
  exit 0
fi

# --rollback (docs/install.md, "Rolling back"): the older release's own install.sh, run from its directory in $lib,
# switches this node back (its units, links and wrappers, with the site config the units name), then this release
# offers the other nodes on a newer one the older release (`pvebakery install-nodes --rollback`)
if [[ -n $rollback ]]; then
  cur=$(readlink "$lib/current" 2>/dev/null) || die "no $lib/current: no release installed to roll back"
  [[ $cur =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "$lib/current points at '$cur', not a release: check it"
  older() { [[ $1 != "$2" && $(printf '%s\n' "$1" "$2" | sort -V | head -n 1) == "$1" ]]; }   # $1 before $2
  # 0.3.0 is the oldest it goes back to: earlier releases' install.sh has no --this-node, and they don't read
  # /etc/pve/pvebakery/pvebakery.yaml (docs/install.md, "Rolling back", has the steps by hand for them)
  floor=0.3.0
  if [[ -z $to ]]; then   # the newest release kept that's older than current, and not older than the floor
    while read -r v; do
      [[ $v != "$cur" ]] || break
      older "$v" "$floor" || to=$v
    done < <({ echo "$cur"; find "$lib" -mindepth 1 -maxdepth 1 -type d -regex '.*/[0-9]+\.[0-9]+\.[0-9]+' \
      -printf '%f\n'; } | sort -uV)
    [[ -n $to ]] || die "no release older than $cur, and $floor or later, in $lib: nothing to roll back to" \
      "(before $floor: docs/install.md, \"Rolling back\", by hand)"
  elif older "$to" "$floor"; then
    die "$to is older than $floor, the oldest --rollback goes back to: docs/install.md, \"Rolling back\", has the" \
      "steps by hand"
  elif older "$cur" "$to"; then
    die "$to is newer than this node's $cur: to move to it, run its install.sh"
  fi
  [[ -f $lib/$to/install.sh && -f $lib/$to/VERSION ]] ||
    die "pvebakery $to isn't in $lib (an install keeps the two newest releases): install it from its tarball"
  # The site config the units were written from, which the older release's units must name too: the one
  # $PVEBAKERY_CONFIG gives, else the one pvebakery-written units name (none: the default search, as theirs)
  if [[ -z ${PVEBAKERY_CONFIG:-} ]]; then
    mapfile -t confs < <(for u in "$units"/*.service; do
        [[ -f $u ]] && grep -q '^# Written by .pvebakery units.' < <(head -c 64 "$u") &&
          sed -n 's/^Environment="PVEBAKERY_CONFIG=\(.*\)"$/\1/p' "$u"
      done | sort -u)
    (( ${#confs[@]} <= 1 )) || die "the units in $units name more than one site config (${confs[*]}):" \
      "run it again with PVEBAKERY_CONFIG set to the one to use"
    if (( ${#confs[@]} == 1 )); then
      export PVEBAKERY_CONFIG=${confs[0]//%%/%}   # systemd's %% is a %
      echo "install.sh: the site config the units name: $PVEBAKERY_CONFIG"
    fi
  fi
  # On $to already: its install.sh runs again all the same (an install again changes only what isn't there yet), so
  # this finishes a rollback that stopped after current moved (systemd, the wrappers)
  if [[ $to == "$cur" ]]; then
    echo "install.sh: this node runs pvebakery $to already: its install.sh again, to finish anything left"
  else
    echo "install.sh: rolling back from pvebakery $cur to $to, with $to's own install.sh"
  fi
  PVEBAKERY_INSTALL_LOCKED=$$ bash "$lib/$to/install.sh" --this-node ||
    die "the rollback to $to failed (above); pvebakery $cur is still in $lib. Once it's fixed, finish it with" \
      "$here/install.sh --rollback $to (current/install.sh may be $to's already)"
  unlock
  # This release's code, from its own directory ($here, resolved before current moved): an older one's install-nodes
  # has no --rollback
  if [[ ${nodes[*]} == none ]]; then
    :
  elif [[ -n $root ]]; then
    echo "install.sh: under DESTDIR, not offered to the other nodes: $here/bin/pvebakery install-nodes --rollback $to"
  else
    echo
    /usr/bin/python3 -I "$here/bin/pvebakery" install-nodes --rollback "$to" "${nodes[@]}" || exit 1
  fi
  exit 0
fi

dest=$lib/$version
install -d -m 755 "$lib" "$root/usr/local/sbin"
rm -rf "$dest.new"
install -d -m 755 "$dest.new"
for f in bin lib install.sh VERSION LICENSE NOTICE README.md docs examples; do
  [[ -e $here/$f ]] && cp -a "$here/$f" "$dest.new/"
done
find "$dest.new" -name __pycache__ -prune -exec rm -rf {} +
[[ -n $root ]] || chown -R root:root "$dest.new"   # root runs it: root's, whoever unpacked the tarball
chmod -R go-w "$dest.new"
if [[ -d $dest ]] && diff -rq "$dest" "$dest.new" >/dev/null; then
  rm -rf "$dest.new"   # this release again, unchanged: the live tree (a running job's) is left alone
else
  rm -rf "$dest.old"   # a run cut off between the renames left one
  [[ ! -d $dest ]] || mv -T "$dest" "$dest.old"   # aside, not deleted under a running job, until the new one is in
  mv -T "$dest.new" "$dest"
  rm -rf "$dest.old"
fi
was=$(readlink "$lib/current" 2>/dev/null || true)   # what current pointed at (a rollback may have changed it)
# The releases pvebakery-written units run now (a versioned path, which a rollback by hand may have changed without
# moving current): read before the units are rewritten, so the prune below keeps them
live=$(grep -ho '/usr/local/lib/pvebakery/[0-9][0-9.]*/bin/pvebakery' "$units/"*.service 2>/dev/null |
  sed -E 's#.*/pvebakery/([0-9.]+)/bin/.*#\1#' | sort -u | paste -sd' ' || true)

# The units first: if they can't be written (a unit file of that name that pvebakery didn't write), nothing is
# switched, and the node runs what it ran
written=$(/usr/bin/python3 -I "$dest/bin/pvebakery" units "$units") ||
  die "the systemd units weren't written (above): nothing switched, the node still runs ${was:-what it ran}"
mapfile -t timers < <(grep -o '[^/]*\.timer$' <<<"$written")
ln -sfn "$version" "$lib/current.new" && mv -T "$lib/current.new" "$lib/current"
ln -sfn "../lib/pvebakery/current/bin/pvebakery" "$root/usr/local/sbin/pvebakery.new" &&
  mv -T "$root/usr/local/sbin/pvebakery.new" "$root/usr/local/sbin/pvebakery"
echo "install.sh: pvebakery $version in $dest"

scan_procs   # (defined above)

# The two newest releases stay (the one before is a rollback: docs/install.md, "Rolling back"), and so do the one
# current pointed at, any the units ran until now and any a running process was started from (a job may run from it)
mapfile -t old < <(find "$lib" -mindepth 1 -maxdepth 1 -type d -regex '.*/[0-9]+\.[0-9]+\.[0-9]+' -printf '%f\n' |
  sort -V | head -n -2)
prune=()
for v in "${old[@]}"; do
  [[ $v == "$version" || $v == "$was" || " $live " == *" $v "* || "$running " == *" $v "* ]] || prune+=("$v")
done
if [[ -n $unsure && ${#prune[@]} != 0 ]]; then
  echo "install.sh: pvebakery ${prune[*]} not removed: pvebakery runs through current or /usr/local/sbin/pvebakery" \
    "(pid$unsure), so which release it runs from isn't known; an install once none does removes them"
  prune=()
fi
for v in "${prune[@]}"; do
  rm -rf "${lib:?}/$v"; echo "install.sh: pvebakery $v removed"
done

# Units pvebakery wrote under another naming.unit_prefix (it was changed, or set only after a first install wrote the
# default's): their timers would run beside the new ones, so they're disabled, but only when these units came from a
# site config: a run that read none (PVEBAKERY_CONFIG not set for a config kept elsewhere) only warns, and leaves a
# working site's timers running. The files are left for you to remove
# The one `units` read, found as pvebakery finds it (config.config_path): $PVEBAKERY_CONFIG, else the cluster
# filesystem's, else the per-node one older releases used, else none (named as the cluster filesystem's, where to
# write it). No mount check here: `units` above already stopped if /etc/pve isn't mounted. Under DESTDIR the two
# default paths are looked for under it (the tests)
pve_conf=/etc/pve/pvebakery/pvebakery.yaml old_conf=/etc/pvebakery/pvebakery.yaml
if [[ -n ${PVEBAKERY_CONFIG:-} ]]; then
  conf=$PVEBAKERY_CONFIG have_conf=
  [[ ! -e $conf ]] || have_conf=y
elif [[ -e $root$pve_conf ]]; then
  conf=$pve_conf have_conf=y
  [[ ! -e $root$old_conf ]] || echo "install.sh: WARNING: $old_conf is never read while $pve_conf is there:" \
    "remove it, on every node" >&2
elif [[ -e $root$old_conf ]]; then
  conf=$old_conf have_conf=y
  echo "install.sh: the site config is $old_conf, on this node only: to keep one copy for every node, move it to" \
    "$pve_conf (docs/install.md, \"Moving the site config to /etc/pve\")"
else
  conf=$pve_conf have_conf=
fi
# One line per old prefix: its timers disabled, still enabled (no config read), failing to disable, or not enabled
declare -A off=() left=() failed=() idle=()
prefixes=()
for t in "$units"/*-daily.timer "$units"/*-summary.timer; do
  [[ -f $t && " ${timers[*]} " != *" ${t##*/} "* ]] || continue
  name=${t##*/}
  grep -q '^# Written by .pvebakery units.' < <(head -c 64 "$t") || continue
  prefix=${name%-daily.timer}; prefix=${prefix%-summary.timer}
  [[ " ${prefixes[*]} " == *" $prefix "* ]] || prefixes+=("$prefix")
  if [[ -n $systemctl ]] && sd is-enabled --quiet "$name" 2>/dev/null; then
    if [[ -z $have_conf ]]; then
      left[$prefix]+=" $name"
    elif sd disable --now "$name"; then   # never fatal: the new units are written and must be enabled
      off[$prefix]+=" $name"
    else
      failed[$prefix]+=" $name"
    fi
  else
    idle[$prefix]+=" $name"
  fi
done
for prefix in "${prefixes[@]}"; do
  if [[ -n ${failed[$prefix]:-} ]]; then
    echo "install.sh: WARNING:${failed[$prefix]} from another naming.unit_prefix couldn't be disabled (above):" \
      "disable it by hand and remove its units ($prefix*), or two daily runs start" >&2
  elif [[ -n ${left[$prefix]:-} ]]; then
    echo "install.sh: WARNING:${left[$prefix]} from another naming.unit_prefix enabled, and there's no $conf: if" \
      "your site config is elsewhere, run this again with PVEBAKERY_CONFIG set to it; else disable it and remove" \
      "its units ($prefix*), or two daily runs start" >&2
  elif [[ -n ${off[$prefix]:-} ]]; then
    echo "install.sh:${off[$prefix]} from another naming.unit_prefix: disabled; remove its units ($prefix*)"
  else
    echo "install.sh: $prefix* units are from another naming.unit_prefix, not enabled: remove them"
  fi
done
echo "install.sh: systemd units in $units: $(grep -o '[^/]*$' <<<"$written" | paste -sd' ')"
if [[ -n $systemctl ]]; then
  sd daemon-reload
  sd enable --now "${timers[@]}"
  if [[ -n $have_conf ]]; then
    echo "install.sh: ${timers[*]} enabled"
  else
    echo "install.sh: ${timers[*]} enabled; they do nothing until $conf is there. Keeping the site config" \
      "outside /etc/pve, or changing naming.unit_prefix, timezone, jobs.max_minutes or jobs.max_builds from its" \
      "default?" \
      "Once it's written, run $lib/current/install.sh --this-node again on every node (with PVEBAKERY_CONFIG" \
      "set to it if it's elsewhere), so the units carry them"
  fi
fi

# The reference secret-source wrappers, in /usr/local/sbin without their suffix (step 4)
sbin=$root/usr/local/sbin
record=$lib/secret-source-wrappers.sha256   # "<name> <sha256>" of each wrapper this script last wrote or found
recorded=$(cat "$record" 2>/dev/null || true)
put=() kept=() lines=()
for w in pvebakery-op.sh:pvebakery-op pvebakery-op-check.py:pvebakery-op-check pvebakery-aws.py:pvebakery-aws; do
  src=$dest/examples/secret-sources/${w%%:*} name=${w##*:}
  to=$sbin/$name
  [[ -f $src ]] || continue
  new=$(sha "$src")
  if [[ -L $to || ( -e $to && ! -f $to ) ]]; then
    kept+=("$name"); continue
  elif [[ -f $to ]]; then
    have=$(sha "$to") ours=
    if [[ $have == "$new" ]] || grep -qxF "$name $have" <<<"$recorded"; then
      ours=y
    else   # a copy made by hand of an installed release's wrapper, as the docs said before this script did it
      for shipped in "$lib"/*/examples/secret-sources/"${w%%:*}"; do
        [[ -f $shipped && $(sha "$shipped") == "$have" ]] && { ours=y; break; }
      done
    fi
    [[ -n $ours ]] || { kept+=("$name"); continue; }
  fi
  if [[ ! -f $to || $(sha "$to") != "$new" ]]; then
    install -m 0755 "$src" "$to.new"
    [[ -n $root ]] || chown root:root "$to.new"
    mv -T "$to.new" "$to"
    put+=("$name")
  fi
  lines+=("$name $new")
done
{ [[ ${#lines[@]} == 0 ]] || printf '%s\n' "${lines[@]}"; } > "$record.new" && mv -T "$record.new" "$record"
[[ ${#put[@]} == 0 ]] || echo "install.sh: secret-source wrappers in $sbin: ${put[*]}"
for name in "${kept[@]}"; do
  echo "install.sh: $sbin/$name isn't one pvebakery wrote (or it was changed): left alone; the reference copy is" \
    "$dest/examples/secret-sources/ (docs/secret-sources.md)"
done

# 1Password's op, from its apt repository (step 5): the signing key pinned to the fingerprint 1Password publishes
# (https://support.1password.com/install-linux/: "signed with the GPG key 3FEF…EA22")
op_fpr=3FEF9748469ADBE15DA7CA80AC2D62742012EA22
[[ -z $root ]] || op_fpr=${PVEBAKERY_OP_KEY_FPR:-$op_fpr}
op_url=https://downloads.1password.com/linux
op_id=AC2D62742012EA22   # the key's long ID: debsig's policy and keyring directories
install_op() {   # in a directory of its own, removed again whatever happened
  local t rc
  t=$(mktemp -d) || return 1
  install_op_in "$t"; rc=$?
  rm -rf "$t"
  return "$rc"
}
install_op_in() {
  local arch t=$1
  arch=$(dpkg --print-architecture) || return 1
  case $arch in amd64|arm64) ;; *) echo "install.sh: --with-op: no op package for $arch" >&2; return 1 ;; esac
  curl -fsS --proto '=https' --tlsv1.2 --max-time 120 -o "$t/key.asc" "$op_url/keys/1password.asc" &&
    /usr/bin/python3 -I "$dest/lib/pvebakery/pgpkey.py" "$t/key.asc" "$op_fpr" "$t/key.gpg" &&
    curl -fsS --proto '=https' --tlsv1.2 --max-time 120 -o "$t/1password.pol" \
      "$op_url/debian/debsig/1password.pol" || return 1
  grep -q "$op_id" "$t/1password.pol" ||
    { echo "install.sh: --with-op: 1password.pol doesn't name the key $op_id" >&2; return 1; }
  # The files this run adds (not ones an earlier --with-op left): removed again if apt fails, so a repository whose
  # key apt rejects isn't left behind to fail every later apt-get update
  local f files added=() had=()
  files=("$root/usr/share/keyrings/1password-archive-keyring.gpg" "$root/usr/share/debsig/keyrings/$op_id/debsig.gpg"
    "$root/etc/debsig/policies/$op_id/1password.pol" "$root/etc/apt/sources.list.d/1password.list")
  for f in "${files[@]}"; do if [[ -e $f ]]; then had+=("$f"); else added+=("$f"); fi; done
  echo "deb [arch=$arch signed-by=/usr/share/keyrings/1password-archive-keyring.gpg] $op_url/debian/$arch stable main" \
    > "$t/1password.list" || return 1
  if install -D -m 0644 "$t/key.gpg" "${files[0]}" && install -D -m 0644 "$t/key.gpg" "${files[1]}" &&
    install -D -m 0644 "$t/1password.pol" "${files[2]}" && install -D -m 0644 "$t/1password.list" "${files[3]}" &&
    apt-get update -q -o Dir::Etc::sourcelist=sources.list.d/1password.list -o Dir::Etc::sourceparts=- \
      -o APT::Get::List-Cleanup=0 && apt-get install -y -q 1password-cli; then
    echo "install.sh: op from 1Password's apt repository: $(op --version 2>/dev/null || echo 'version unknown')"
    return 0
  fi
  if [[ ${#added[@]} != 0 ]]; then
    rm -f "${added[@]}"
    echo "install.sh: --with-op: removed the files it added: ${added[*]}" >&2
  fi
  [[ ${#had[@]} == 0 ]] ||
    echo "install.sh: --with-op: kept the ones that were there before it, as this run rewrote them: ${had[*]}" >&2
  return 1
}
op_failed=
if [[ -n $with_op ]] && ! install_op 9>&-; then
  op_failed=y
  echo "install.sh: --with-op: op not installed (above); pvebakery $version is installed all the same" >&2
fi

if [[ $conf == "$pve_conf" ]]; then where="once for every node, in the cluster filesystem"
else where="the same file on every node"; fi
# pvebakery init refuses when a site config is there, so it's named only when there's none: then $conf is the
# /etc/pve one, as a $PVEBAKERY_CONFIG that isn't there already stopped `units` above
if [[ -n $have_conf ]]; then
  conf_next="the site config: $conf, $where, is there already: pvebakery check validates it"
else
  conf_next="the site config: $conf, $where. pvebakery init, as root on the node to be the runner,
    writes it from $dest/examples/pvebakery.yaml (docs/config.md); with --example hello it also
    copies a tree to try and runs check, storage and cache (README.md, \"Try it\")"
fi
cat <<EOF

Next, once per cluster unless it says otherwise (README.md, "Install"; docs/install.md; docs/config.md):
  - $conf_next
  - the tree, on every node, where the config's tree says (default /etc/pvebakery/tree): pvebakery check validates it
  - a secret source (docs/secret-sources.md), if guests take secrets: its provider's CLI on every node that can be
    the runner (install.sh --with-op for 1Password's op), its credential once with pvebakery secret-source
    set-credential SOURCE, then pvebakery secret-source check --ref SOURCE=REF
  - on the runner, unless init ran it: pvebakery storage (the datasets and the Proxmox storage, on every node)
EOF

unlock
# The cluster's other nodes, from the release just installed (it carries its install.sh for them)
if [[ -z $root && ${nodes[*]} != none ]]; then
  echo
  /usr/bin/python3 -I "$dest/bin/pvebakery" install-nodes "${nodes[@]}" ${with_op:+--with-op} || exit 1
fi
[[ -z $op_failed ]] || exit 1
