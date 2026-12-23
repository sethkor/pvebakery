#!/bin/bash
# The launch templates' launchCommand, as root: `warm-pool-launch dispatcher` or `warm-pool-launch worker`. Everything
# for both roles is in the image, and each service's unit has a condition on a file only its own role's guests get.
set -euo pipefail
case ${1:-} in
  dispatcher)
    install -d -m 0750 -o warmpool -g warmpool /data/jobs
    # This slot's own key to the workers, on its root disk: pvebakery reads the .pub and gives it to each worker
    key=/etc/pvebakery/pool-key
    [[ -e $key ]] || ssh-keygen -q -t ed25519 -N '' -C warm-pool -f "$key"
    chown warmpool:warmpool "$key"
    systemctl restart warm-pool.service
    ;;
  worker)
    # sshd's host keys are made by cloud-init at first boot. pvebakery has written worker-key by now, so sshd's
    # condition holds, at this start and at every boot from the snapshot
    timeout 90 cloud-init status --wait >/dev/null 2>&1 || true
    systemctl restart ssh.service
    ;;
  *)
    echo "usage: warm-pool-launch dispatcher|worker" >&2
    exit 2
    ;;
esac
