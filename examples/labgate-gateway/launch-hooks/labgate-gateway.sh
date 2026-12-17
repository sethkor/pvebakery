#!/usr/bin/env bash
# The labgate-gateway launch template's launch hook: run by pvebakery as root on the container's node with its VMID,
# after every first start of a root filesystem (a launch, a refresh, a put-back) and before the health check. Its
# output is logged: it prints key names, never a value.
#   1. labgate-launch in the guest: the callers' keys checked and installed, the gateway user's config directory on
#      the data volume made ready (components/labgate-gateway/1.0.0/labgate-launch).
#   2. The device keys pvebakery wrote from the template's secrets: into the guest's secrets directory, one file per
#      key, named after it, imported with `labgate-api --import-keys` as root with the gateway user's HOME. It takes
#      all of them or none, tests each device whose key changed before it replaces secrets.env, and removes the files
#      once it has. A non-zero exit fails this hook, so pvebakery fails the launch, or puts a refresh's old root
#      filesystem back, with secrets.env unchanged. No directory or an empty one (no secrets in the template, or a
#      put-back root filesystem whose keys were imported already): nothing to import.
set -Eeuo pipefail
VMID=${1:?usage: labgate-gateway.sh <vmid>}
if [[ ! $VMID =~ ^[1-9][0-9]{2,8}$ ]]; then
  echo "labgate-gateway: not a VMID: $VMID" >&2
  exit 2
fi
SECRETS=/etc/pvebakery/secrets   # <guest.config_dir>/secrets: a site that sets guest.config_dir changes it here too
pct exec "$VMID" -- /usr/local/sbin/labgate-launch
# Skip only on a clear "none": a pct exec that fails for another reason fails the hook, never skips the import
# shellcheck disable=SC2016 # $1 and $(...) are the container's, expanded inside it
delivered=$(pct exec "$VMID" -- sh -c 'if test -d "$1" && test -n "$(ls -A "$1")"; then echo keys; else echo none; fi' sh "$SECRETS")
case $delivered in
  none) echo "labgate-gateway: no keys delivered in $SECRETS: nothing to import"; exit 0 ;;
  keys) ;;
  *) echo "labgate-gateway: couldn't tell whether keys were delivered in $SECRETS" >&2; exit 1 ;;
esac
if ! out=$(pct exec "$VMID" -- env HOME=/var/lib/labgate /usr/local/bin/labgate-api --import-keys "$SECRETS" 2>&1); then
  echo "labgate-gateway: labgate-api --import-keys failed, secrets.env unchanged: $(tr '\n' ';' <<<"$out" | cut -c1-500)" >&2
  exit 1
fi
echo "labgate-gateway: $(tr '\n' ';' <<<"$out" | cut -c1-300)"
