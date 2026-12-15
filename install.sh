#!/usr/bin/env bash
# Install this pvebakery release on a Proxmox VE node, as root, from the unpacked release tarball:
#
#   tar -xzf pvebakery-vX.Y.Z.tar.gz && cd pvebakery-vX.Y.Z && ./install.sh [--all-nodes | --this-node]
#
# Run it on one node: it then offers the release to the cluster's other nodes (step 5). Every node needs it (the
# runner can move; every node runs the timers, and all but the runner exit quietly). Running it again, or a newer
# release's, upgrades in place. What it does:
#   1. Checks this is a Proxmox VE node with python3 3.11 or later, and installs Debian's python3-yaml if it's missing
#      (pvebakery's only dependency).
#   2. Copies the release to /usr/local/lib/pvebakery/<version>, then writes the systemd units from it (`pvebakery
#      units`, named for the site config's naming.unit_prefix) into /etc/systemd/system; if they can't be written,
#      it stops there with nothing switched. Then it points /usr/local/lib/pvebakery/current at the release and
#      /usr/local/sbin/pvebakery at current/bin/pvebakery (a rename each, so a command never sees half of one).
#   3. Reloads systemd and enables the daily and weekly-summary timers. Until there's a site config they exit quietly
#      ($PVEBAKERY_CONFIG, else /etc/pve/pvebakery/pvebakery.yaml, else the per-node /etc/pvebakery/pvebakery.yaml
#      older releases used), as they do on every node that isn't the runner, so install.sh needn't run again once
#      it's written, unless the units carry something from it: a config kept elsewhere ($PVEBAKERY_CONFIG, which
#      must then be there on every node), naming.unit_prefix or jobs.max_minutes. The config the search finds isn't
#      named in the units: they find it as pvebakery does, so it can move to /etc/pve without installing again.
#      Timers pvebakery wrote under another naming.unit_prefix are disabled when this run read a site config,
#      so two daily runs never start. While /etc/pve isn't mounted (pve-cluster down), pvebakery stops with an error
#      rather than search on (docs/config.md, "Where it lives"): the timers' runs fail, and so does this script, at
#      `pvebakery units`.
#   4. Prints what's left: the site config (docs/config.md; examples/pvebakery.yaml is a full one), the tree, and
#      `pvebakery storage` on the runner.
#   5. Unless --this-node: `pvebakery install-nodes` lists the cluster's other nodes and their releases, and installs
#      this one, over the cluster's root SSH, on each online node with none or an older one: after asking, or on
#      every one with --all-nodes. With no terminal and no --all-nodes it asks nothing and installs on none of them.
#      The exit is 1 if any node failed, or if the other nodes couldn't be read (installed here all the same).
# Every installed release carries this script: /usr/local/lib/pvebakery/current/install.sh --this-node runs it again
# on a node that never had the tarball unpacked.
# It never writes a site config, a tree or anything under the image storage, and keeps the two newest releases.
#
# DESTDIR=DIR installs under DIR instead of / and skips the package check, systemd and the other nodes (the tests use
# it).
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${DESTDIR:-}
die() { echo "install.sh: $*" >&2; exit 1; }
nodes=()   # install-nodes' options; --this-node: none of it
for arg; do
  case $arg in
    --all-nodes) [[ ${nodes[*]} != none ]] || die "--all-nodes or --this-node, not both"; nodes=(--all-nodes) ;;
    --this-node) [[ ${nodes[*]} != --all-nodes ]] || die "--all-nodes or --this-node, not both"; nodes=(none) ;;
    *) die "usage: install.sh [--all-nodes | --this-node]" ;;
  esac
done

version=$(cat "$here/VERSION" 2>/dev/null) || die "no VERSION beside install.sh: run it from the unpacked release"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "VERSION says '$version', not X.Y.Z"
[[ -f $here/bin/pvebakery && -d $here/lib/pvebakery ]] || die "no bin/pvebakery or lib/pvebakery beside install.sh"

if [[ -z $root ]]; then
  [[ $(id -u) == 0 ]] || die "run it as root"
  [[ -x /usr/bin/pvesh ]] || die "no /usr/bin/pvesh: this isn't a Proxmox VE node"
  # /usr/bin/python3, as the units run it, and -I: no yaml.py from the directory this was run in, as root
  /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "/usr/bin/python3 is older than 3.11"
  if ! /usr/bin/python3 -I -c 'import yaml' 2>/dev/null; then
    echo "install.sh: installing python3-yaml"
    apt-get install -y -q python3-yaml
  fi
fi

lib=$root/usr/local/lib/pvebakery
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
units=$root/etc/systemd/system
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

# The two newest releases stay (the one before is a rollback: README.md, "Install"), and so do the one current pointed
# at and any the units ran until now (a job may run from it)
mapfile -t old < <(find "$lib" -mindepth 1 -maxdepth 1 -type d -regex '.*/[0-9]+\.[0-9]+\.[0-9]+' -printf '%f\n' |
  sort -V | head -n -2)
for v in "${old[@]}"; do
  [[ $v == "$version" || $v == "$was" || " $live " == *" $v "* ]] ||
    { rm -rf "${lib:?}/$v"; echo "install.sh: pvebakery $v removed"; }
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
    "$pve_conf (README.md, \"Moving the site config to /etc/pve\")"
else
  conf=$pve_conf have_conf=
fi
for t in "$units"/*-daily.timer "$units"/*-summary.timer; do
  [[ -f $t && " ${timers[*]} " != *" ${t##*/} "* ]] || continue
  name=${t##*/}
  grep -q '^# Written by .pvebakery units.' < <(head -c 64 "$t") || continue
  prefix=${name%-daily.timer}; prefix=${prefix%-summary.timer}
  if [[ -z $root ]] && systemctl is-enabled --quiet "$name" 2>/dev/null; then
    if [[ -n $have_conf ]]; then
      systemctl disable --now "$name"
      echo "install.sh: $name is from another naming.unit_prefix: disabled; remove its units ($prefix*)"
    else
      echo "install.sh: WARNING: $name is from another naming.unit_prefix and enabled, and there's no $conf: if" \
        "your site config is elsewhere, run this again with PVEBAKERY_CONFIG set to it; else disable $name and" \
        "remove its units ($prefix*), or two daily runs start" >&2
    fi
  elif [[ " ${said:-} " != *" $prefix "* ]]; then
    echo "install.sh: $prefix* units are from another naming.unit_prefix, not enabled: remove them"
  fi
  said="${said:-} $prefix"
done
echo "install.sh: systemd units in $units: $(grep -o '[^/]*$' <<<"$written" | paste -sd' ')"
if [[ -z $root ]]; then
  systemctl daemon-reload
  systemctl enable --now "${timers[@]}"
  if [[ -n $have_conf ]]; then
    echo "install.sh: ${timers[*]} enabled"
  else
    echo "install.sh: ${timers[*]} enabled; they do nothing until $conf is there. Keeping the site config" \
      "outside /etc/pve, or changing naming.unit_prefix or jobs.max_minutes from its default? Once it's written," \
      "run $lib/current/install.sh --this-node again on every node (with PVEBAKERY_CONFIG set to it if it's" \
      "elsewhere), so the units carry them"
  fi
fi

if [[ $conf == "$pve_conf" ]]; then where="once for every node, in the cluster filesystem"
else where="the same file on every node"; fi
cat <<EOF

Next, once per cluster unless it says otherwise (README.md, "Install"; docs/config.md):
  - the site config: $conf, $where ($dest/examples/pvebakery.yaml is a full one;
    docs/config.md, "Where it lives")
  - the tree, on every node, where the config's tree says (default /etc/pvebakery/tree): pvebakery check validates it
  - on the runner: pvebakery storage (the datasets and the Proxmox storage, on every node)
EOF

# The cluster's other nodes, from the release just installed (it carries its install.sh for them)
if [[ -z $root && ${nodes[*]} != none ]]; then
  echo
  /usr/bin/python3 -I "$dest/bin/pvebakery" install-nodes "${nodes[@]}" || exit 1
fi
