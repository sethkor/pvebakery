# home-assistant (VM)

[Home Assistant](https://www.home-assistant.io/) as a VM image: Home Assistant's official Docker image (the install
method Home Assistant calls "Home Assistant Container") on Docker Engine in a Debian 13 VM, not in an LXC container.
Built from a recipe and tested before it's published. The guest keeps its identity, with `/config` on a data volume,
so a new release or a Debian security fix replaces the whole root disk and loses nothing. A complete tree of its own.

OS: Debian 13 (the genericcloud image); not built on Ubuntu.

| File | What |
|---|---|
| `components/home-assistant/1.0.0.yml` | Docker Engine from Debian's packages (`docker.io` and `docker-cli`), then Home Assistant's official image pulled by the index digest the recipe pins (with the release it must be), and a systemd unit that runs it with host networking and `/config` on the data volume. Its validate phase checks the image is the version named (Home Assistant's own `__version__`) and that the image holds no `/config`. Its test phase starts the real unit on a stand-in volume and waits for Home Assistant to answer and offer onboarding |
| `recipes/home-assistant/1.0.0.yml` | `kind: vm`, parent the Debian 13 genericcloud image, Home Assistant 2026.12.2 and its digest, a 12 GiB root disk (the image is about 2 GiB unpacked) |
| `infrastructure/default.yml` | As in `hello`. Its build instances need HTTPS to `ghcr.io` and its blob storage (`pkg-containers.githubusercontent.com`) for the image |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/home-assistant.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/home-assistant.yml` | A `same-identity` VM, 9091, 2 cores, 2048 MiB; a 16 GiB data volume on `/var/lib/homeassistant`, mounted as the container's `/config`; refreshed between 03:00 and 05:00; HA and replication off (see [USB sticks](#usb-sticks)) |

Beside the component, in `components/home-assistant/1.0.0/`: `homeassistant.service`, the unit, and
`homeassistant-check`, the launch template's health checks (`image` for the baked one, `running` for the launch's).

Once it's launched, open `http://<the guest's address>:8123` and onboard as with any new Home Assistant.

## Compared with the helper scripts

Most people running Home Assistant on Proxmox VE started with the
[Proxmox VE Helper-Scripts](https://github.com/community-scripts/ProxmoxVE) (the original scripts, now kept up by
the community): one command on the node, and a working install a few minutes later. They're the fastest way to a first
install, and this example doesn't replace them for that. pvebakery is for every install after the first:

| | Helper scripts (`ct/homeassistant.sh`, `vm/haos-vm.sh`) | This example |
|---|---|---|
| How it's made | `curl \| bash` of the scripts' `main` branch, run once on the node | A recipe in your git tree, built and tested by the pipeline |
| Home Assistant version | `:stable` on the day you ran it | Pinned by digest, checked to be the release named. A new release is a new recipe version: a reviewed change |
| Updating | In the guest, by hand (`docker pull`, Portainer) or by Home Assistant OS | A rebuild and a refresh at night; a release that fails its health check is rolled back by itself |
| The OS underneath | Patched in place, if at all | A fresh image with every Debian fix, at least every 30 days |
| Proof it works | Whatever you check after | A test instance before it's published, a health check at every refresh, and an integrity baseline to audit the guest against |

**Want add-ons?** Stay on Home Assistant OS (`haos-vm.sh`, or the official image). Add-ons need its Supervisor,
which Home Assistant Container doesn't have, and Home Assistant OS already updates itself with A/B slots and
rollback, so pvebakery has nothing to add there. Most add-ons are containers you can run beside Home Assistant
yourself (a second unit in a component of your own) if you move.

## Updates

Home Assistant updates by a new recipe version, never in the guest: the unit runs with `--pull=never`, so it only
ever starts the image baked in, whatever else is pulled in the guest. For a new release:

1. Get its index digest, from any machine with Docker:
   `docker buildx imagetools inspect ghcr.io/home-assistant/home-assistant:2026.12.3`, the `Digest:` line.
2. Copy `recipes/home-assistant/1.0.0.yml` to the next version with that `version` and `digest`, and point the
   pipeline at it.
3. Read the release notes' breaking changes, as with any update. The next build tests it; the refresh window moves
   the guest. A refresh whose health check fails puts the old root disk back by itself. If the new release passes
   but misbehaves, set the launch template's `pin:` to the previous image file and `pvebakery refresh
   home-assistant`. The data volume is never rolled back: Home Assistant may have migrated its database, so take a
   backup in Home Assistant first (Settings → System → Backups) when a release says it changes the recorder.

Debian and Docker Engine updates come with every rebuild, by themselves.

## USB sticks

A Zigbee, Z-Wave or Thread radio on USB is passed through in two steps. Both outlast a refresh, which replaces only
the root disk (`scsi0`) and keeps the rest of the VM's config.

1. On the node, give the VM the stick by its USB ID (`lsusb`):
   `qm set 9091 --usb0 host=10c4:ea60`.
2. In the launch template's `files`, hand the device to the container, by its stable name inside the guest:

   ```yaml
   files:
     - path: /etc/pvebakery/homeassistant.env
       content: |
         HA_DOCKER_ARGS=--device /dev/serial/by-id/usb-Silicon_Labs_CP2102N_USB_to_UART_Bridge_Controller_0001-if00-port0
   ```

   then `pvebakery refresh home-assistant`, which rewrites the file in the guest. The unit reads it when it
   starts, so restart it, from the node: `qm guest exec 9091 -- systemctl restart homeassistant` (a refresh onto a
   new image starts it with the file anyway).

The unit leaves out the `--privileged` that Home Assistant's own `docker run` has: a device is handed over by name
instead. An integration that needs more (Bluetooth through the host's BlueZ, which you'd install with an adapter)
takes its flags in `HA_DOCKER_ARGS` the same way, `--privileged` included if you choose it.

A stick ties the VM to the node it's plugged into, which is why the template leaves `ha` and `replicate` off. With
no USB devices (every integration over the network, or a network-attached coordinator), set both to `true`: the data
volume is then replicated to every node and HA restarts the guest elsewhere if its node fails, with up to one
replication interval of history lost.

## Moving an existing install

`/config` is everything Home Assistant keeps, so moving is copying it onto the data volume, with Home Assistant
stopped on both sides:

- **From the helper scripts' container** (`ct/homeassistant.sh`): its `/config` is the Docker volume `hass_config`,
  at `/var/lib/docker/volumes/hass_config/_data` in that container.
- **From Home Assistant OS:** a full backup's `homeassistant.tar.gz` holds `/config`; add-ons and their data don't
  come across. Home Assistant's
  [backup integration](https://www.home-assistant.io/integrations/backup/) says it restores on every installation
  type, which avoids copying files by hand; this example hasn't been tried that way yet.

Stop Home Assistant in the new guest (`systemctl stop homeassistant`), copy the files into `/var/lib/homeassistant`
(hidden ones too: `.storage` holds the integrations and users), then `systemctl start homeassistant`. The image has
no SSH key of yours; use whatever you use to reach your guests, or the node's console.

The paths under `/etc/pvebakery` (the unit's optional environment file, the launch template's `files`) are the site
config's `guest.config_dir` default, and the component's `/tmp/pvebakery-components/home-assistant/` paths are
`naming.component_dir`'s: a site that changes either edits those lines too.

## Minimum requirements

Not measured yet: what this tree sets, and what Home Assistant asks for (2 GB of memory and 32 GB of storage for a
whole system with add-ons; without them, less).

| What | Size |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 12 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (34 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | The build and test instances' root disks, and the guest's 12 GiB root disk (plus the previous one, kept for rollback) and 16 GiB data volume; with `replicate: true`, a replica of both on every other node |
| Guest (`launch-templates/home-assistant.yml`) | 2 cores, 2048 MiB, a 16 GiB data volume |
