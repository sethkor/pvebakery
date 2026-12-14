#!/usr/bin/env bash
# Fixture launch hook: run as root on the container's node with its VMID, after each first start of a root filesystem
# (a launch, a refresh, a put-back) and before the health check. Writes one file into the container.
set -Eeuo pipefail
VMID=${1:?usage: hello-hook.sh <vmid>}
if [[ ! $VMID =~ ^[1-9][0-9]{2,8}$ ]]; then
  echo "hello-hook: not a VMID: $VMID" >&2
  exit 2
fi
# shellcheck disable=SC2016 # $(hostname) is the container's, expanded inside it
pct exec "$VMID" -- sh -c 'mkdir -p /etc/hello && echo "hooked on $(hostname)" > /etc/hello/hooked'
