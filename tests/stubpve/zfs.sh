#!/usr/bin/env bash
# stubpve's zfs, for the storage setup: datasets in $STUBPVE/datasets (one per line). The pool $STUBPVE_POOL (default
# rpool) always exists; the dataset $STUBPVE_DATASET (default <pool>/pvebakery) and its children are mounted under
# $STUBPVE_BASE (default $STUBPVE/base): <dataset>/lib at $STUBPVE_BASE/lib. Injected: $STUBPVE/nopool (the pool isn't
# imported), $STUBPVE/unmounted (the children aren't mounted). Every call is appended to $STUBPVE/calls.
set -euo pipefail
pool=${STUBPVE_POOL:-rpool}
dataset=${STUBPVE_DATASET:-$pool/pvebakery}
base=${STUBPVE_BASE:-$STUBPVE/base}
echo "zfs $*" >>"$STUBPVE/calls"
touch "$STUBPVE/datasets"
ds=${!#}
case $1 in
  list)
    [[ ! -e $STUBPVE/nopool ]] || exit 1
    [[ $ds == "$pool" ]] || grep -qxF -- "$ds" "$STUBPVE/datasets" ;;
  create)
    echo "$ds" >>"$STUBPVE/datasets"
    mkdir -p "$base${ds#"$dataset"}" ;;
  set) ;;
  get)
    if [[ $* == *" mounted "* ]]; then
      if [[ -e $STUBPVE/unmounted ]]; then echo no; else echo yes; fi
    else
      echo "$base${ds#"$dataset"}"
    fi ;;
  *) echo "stubpve zfs: unexpected $*" >&2; exit 9 ;;
esac
