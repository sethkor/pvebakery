# frigate (VM)

[Frigate](https://frigate.video/) as a VM image: Frigate's official Docker image on Docker Engine in a Debian 13 VM, not
in an LXC container, which Frigate doesn't officially support. Built from a recipe and tested before it's published: the
test runs real object detection on a sample clip. The guest keeps its identity, with Frigate's configuration and
database on a data volume, so a new release or a Debian security fix replaces the whole root disk and loses neither. It
needs no camera and no GPU to try; an Intel iGPU can be passed through. A complete tree of its own.

OS: Debian 13 (the genericcloud image, moved to Debian's standard kernel); not built on Ubuntu.

> **Built, launched, refreshed and rolled back on the CPU; refreshed, and put back after a failed health check, with
> an Intel iGPU; NFS hasn't been tried.** On 2026-12-25 this tree ran with pvebakery 0.13.0 on a single Proxmox VE
> 9.3.1 node, itself a VM, with only the node's name changed (and, for the rollbacks, a `pin` and a health check made
> to fail in a test copy), and snapshots turned on in Frigate. Its image built, the VM launched and passed its health
> check, the login worked and port 5000 couldn't be reached from another machine. A refresh onto a new image, a
> rollback by hand and one from a failing health check each kept the configuration, the recorded events, the login and
> the MAC address. A line set on the VM by hand (`rng0`, not a GPU) was kept too. Both images had Frigate 0.18.4, so a
> change of Frigate version hasn't been tried, up or down. On 2026-12-26 a VM on a physical node ran it with [an iGPU
> passed through](#intel-igpu). The [NFS](#recordings) steps haven't been tried, and nor has a real camera.

| File | What |
|---|---|
| `components/frigate/1.0.0.yml` | Debian's standard kernel in place of the cloud one, with a reboot into it and Intel's graphics firmware; Docker Engine from Debian's packages (`docker.io`); Frigate's official image pulled by the index digest the recipe pins; the sample clip, checked by sha256; a systemd unit. Its validate phase checks the image is the version named and that the image holds no state of Frigate's. Its test phase starts the real unit on a stand-in volume and waits until Frigate detects objects in the clip |
| `recipes/frigate/1.0.0.yml` | `kind: vm`, parent the Debian 13 genericcloud image, Frigate 0.18.4 and its digest, a 16 GiB root disk (Frigate's Docker image is about 6 GiB unpacked) |
| `infrastructure/frigate.yml` | As `hello`'s `default.yml`, with 4 GiB of memory. Its build instances need HTTPS to `ghcr.io` and its blob storage (`pkg-containers.githubusercontent.com`) for the image, and to `github.com` and `raw.githubusercontent.com` for the clip |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/frigate.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/frigate.yml` | A `same-identity` VM, 9092, 4 cores, 4096 MiB; a 16 GiB data volume on `/var/lib/frigate`; refreshed between 03:00 and 05:00; HA and replication off (see [Intel iGPU](#intel-igpu)) |

Beside the component, in `components/frigate/1.0.0/`: `frigate.service`, the unit; `frigate-run`, what it runs;
`frigate-check`, the health checks (`image` for the baked one, `running` for the launch's, `detecting` for the build's
test); `config.yaml`, the sample configuration; `non-free-firmware.sources`, Debian's repository for the firmware.

## First login

Open `https://<the guest's address>:8971` (Frigate's own self-signed certificate). The user is `admin`; Frigate makes
its password at the first start and prints it in its log. Read it on the node:

```sh
qm guest exec 9092 -- sh -c 'journalctl -u frigate --no-pager | grep "Password:" | tail -n 1'
```

Then change it in Frigate (Settings, Users). Do both before the first refresh: the password lasts, but the log that
shows it is on the root disk, so after a refresh the command finds nothing. Lost it? Put `reset_admin_password: true`
under `auth:` in the configuration, restart Frigate, read the log again and take the line out.

Only 8971 is published. Frigate's port 5000 has no login and gives whoever reaches it an administrator's rights, so it
isn't published, and the health check asks it from inside the container. Don't publish it on the guest's 127.0.0.1
either: with Debian 13's Docker (26), other hosts on the same network can reach a port published there, which Docker 28
stopped. Frigate's RTSP restream (8554) and WebRTC (8555) aren't published either: for WebRTC, set
`FRIGATE_DOCKER_ARGS=-p 8555:8555/tcp -p 8555:8555/udp` in the launch template's `files`.

## Your cameras

The first launch puts a sample configuration on the data volume, one camera that plays a clip in a loop. From then on
the configuration is yours, and no refresh changes it: edit it in Frigate, or `/var/lib/frigate/config/config.yml` in
the guest. Add your cameras, take out `sample`, and restart Frigate.

Each camera takes shared memory for its decoded frames. `FRIGATE_SHM_SIZE` in the launch template's `files` is 512 MiB
as shipped; [Frigate's documentation](https://docs.frigate.video/frigate/installation) has the calculation. A change to
`files` reaches the guest with `pvebakery refresh frigate`, but the unit reads the file only when it starts, so restart
it, from the node: `qm guest exec 9092 --timeout 120 -- systemctl restart frigate`.

The health check fails when Frigate is in safe mode, which is how it starts, with no cameras, on a configuration it
refuses. So a release that no longer accepts yours is rolled back by itself. It also means a refresh can't pass while
the configuration is broken: fix it first. The check gives a new release about 10 minutes to start, a database migration
included, before the refresh is rolled back.

On the test node (a VM with 6 cores of a desktop CPU) the first launch took 96 seconds and a refresh 99, with the VM down
for 75 of them. Neither had a database to migrate.

## Recordings

Recording is off in the sample. Snapshots and clips go to the data volume (`/var/lib/frigate/media`), which holds the
database too: recordings would fill it, and with `replicate: true` be copied to every other node. Send them to an NFS
server instead. Do this before you turn recording on, since files already on the data volume aren't moved:

1. Export a directory over NFSv4 to the guest's address. Frigate writes as root, so the export needs `no_root_squash`,
   or `all_squash` with an `anonuid` that owns the directory.
2. In the launch template's `files`:

   ```yaml
   files:
     - path: /etc/pvebakery/frigate.env
       content: |
         FRIGATE_DOCKER_ARGS=
         FRIGATE_NFS=nas.example.com:/export/frigate
         FRIGATE_SHM_SIZE=512m
   ```

   then `pvebakery refresh frigate`, and restart the unit as above.
3. Turn on `record` in Frigate's configuration, with a retention that fits the export.

The unit mounts the export before it starts the container. If it can't, Frigate stays down and the unit keeps trying, so
nothing is recorded to the root disk by mistake. A refresh onto a new image while the NFS server is down fails and puts
the old root disk back, and Frigate stays down on that one too until the server answers.

**Keep the database where it is**: Frigate warns that file locking on NFS and SMB is
unreliable, which can corrupt it.

## Intel iGPU

Frigate can detect objects with OpenVINO and decode video with VAAPI on an Intel iGPU, 6th generation (Skylake) or
newer.

**Tried on 2026-12-26** with pvebakery 0.13.0 and Frigate 0.18.4, on one physical Proxmox VE 9 node with an 8th
generation Core i7 (UHD Graphics 630), on the sample clip. The tree had that site's own settings (names, network, a
12 GiB root disk and a 4 GiB data volume, refreshed only by hand):

- The kernel's counters showed the detector and the clip's decoding both running on the iGPU.
- Two refreshes, and one whose health check was made to fail so that the old root disk went back, each kept the
  `hostpci0` line, the recorded events, the login and the MAC address. The second refresh and the put-back were done
  with Frigate already on the iGPU: its configuration was unchanged and it was on the iGPU again by itself. All of them
  used the same image; a rollback to an older one by `pin` hasn't been tried with an iGPU.
- Detection took about 12 ms a frame on the iGPU and 9 on the CPU, from a few readings, so it wasn't faster here.
  How much work it takes off the CPU wasn't measured.
- With the VM stopped and the line deleted, the commands at the end of this section gave the iGPU back to the node's
  driver, without a reboot.

Not tried: any other iGPU generation, `xe`, or a node whose screen is in use. How it works:

- **It outlasts a refresh and a rollback.** Both set only the root disk (`scsi0`) and any template field that changed,
  and leave the rest of the VM's config alone, a `hostpci0` line included.
- **The kernel has the driver.** Debian's cloud kernel has no graphics drivers at all, so the component installs the
  standard one (`i915` and `xe`), with the firmware that 12th generation and newer iGPUs need.
- **The machine type is Proxmox VE's default**, i440fx, since pvebakery sets none. PCI passthrough works on it, but
  `pcie=1` doesn't: that needs q35. The VM's display is its serial console, so the iGPU is its only graphics card,
  which is probably why it hung without `rombar=0` (step 2).

The node gives up its iGPU while the VM runs: its own screen goes dark, and no other guest can use it (VirGL, or a
container with `/dev/dri`). A screenless node you can reach only over the network is the usual case. Proxmox VE's
[PCI passthrough](https://pve.proxmox.com/wiki/PCI_Passthrough) page covers the node's side; check there that the IOMMU
is on.

1. Launch the VM first, and see it work on the CPU.
2. On the node, find the iGPU's address, usually `00:02.0`, and give it to the VM, which must stop for it:

   ```sh
   lspci -nn | grep -Ei 'vga|display'
   qm shutdown 9092
   qm set 9092 --hostpci0 0000:00:02.0,rombar=0
   qm start 9092
   ```

   Keep `rombar=0`, which hides the iGPU's own boot ROM from the VM. Without it, the tested VM hung before its
   operating system: running, one core busy, nothing read from its disk and no guest agent. If that happens,
   `qm stop 9092`, set the line again with `rombar=0` and start it. The node's kernel log may show one `i915` warning
   as its driver lets go of the iGPU; the tested node carried on.

   Once it has booted, `qm guest exec 9092 -- ls /dev/dri` should list `renderD128`.
3. Hand it to the container: `FRIGATE_DOCKER_ARGS=--device /dev/dri/renderD128` in the launch template's `files`, then
   `pvebakery refresh frigate`. Set it only once the guest has the device: without it, the container doesn't start.
4. In Frigate's configuration, set the detector's `device: GPU`. Decoding needs nothing: Frigate finds VAAPI by itself
   (`hwaccel_args: preset-vaapi` under `ffmpeg:` forces it). Restart the unit as above.

To undo it, reverse the steps: `device: CPU`, `FRIGATE_DOCKER_ARGS=` empty, then `qm set 9092 --delete hostpci0` with
the VM stopped. The node's own driver doesn't take the iGPU back by itself. As root on the node, with the VM
still stopped, the address from step 2 and the driver the node used before (`i915` here):

```sh
echo 0000:00:02.0 > /sys/bus/pci/drivers/vfio-pci/unbind
echo > /sys/bus/pci/devices/0000:00:02.0/driver_override
echo 0000:00:02.0 > /sys/bus/pci/drivers/i915/bind
```

Then start the VM. Restarting the node instead should do the same, unless you set the node up to keep its driver off the
iGPU; that wasn't tried.

The iGPU ties the VM to its node, which is why the template leaves `ha` and `replicate` off. Without one, set both to
`true`: HA then restarts the guest elsewhere if its node fails, with up to one replication interval of the database
lost.

## Updates

Frigate updates by a new recipe version, never in the guest: the unit runs with `--pull=never`, so it only ever starts
the image baked in. For a new release:

1. Get its index digest, from any machine with Docker: `docker buildx imagetools inspect
   ghcr.io/blakeblackshear/frigate:<version>`, the `Digest:` line.
2. Copy `recipes/frigate/1.0.0.yml` to the next version with that `version` and `digest`, and point the pipeline at it.
3. Read the release notes' breaking changes. The next build tests it; the refresh window moves the guest, and a refresh
   whose health check fails puts the old root disk back by itself. The data volume is never rolled back, and a new
   release may migrate the configuration and the database at its first start, so copy `/var/lib/frigate/config` first
   when the release notes mention either.

To go back to an earlier image yourself, add `pin: <image file>` to the launch template (`pvesm list pvebakery` lists
them, `img-frigate-1.0.0-1.qcow2`, say), then `pvebakery refresh frigate`. Take the line out when you want new images
again. The data volume isn't rolled back. If the newer image had a newer Frigate, it may have migrated the configuration
and the database, so before that refresh stop Frigate (`qm guest exec 9092 --timeout 120 -- systemctl stop frigate`) and
put your copy of `/var/lib/frigate/config` back: on a configuration it refuses, the older Frigate fails its health check
and the refresh is undone.

Debian, its kernel and Docker Engine are updated with every rebuild, by themselves.

## The sample clip

`person-bicycle-car-detection.mp4` from Intel's [sample-videos](https://github.com/intel-iot-devkit/sample-videos),
licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), unchanged. The build downloads it, so it's in the
image you build and not in this repository: keep this credit if you share the image.

The paths under `/etc/pvebakery` (the unit's optional environment file, the launch template's `files`) are the site
config's `guest.config_dir` default, and the component's `/tmp/pvebakery-components/frigate/` paths are
`naming.component_dir`'s: a site that changes either edits those lines too.

## Minimum requirements

What this tree sets. On the test node the guest used about 1.3 GiB of its memory with the sample camera, and 7.1 GiB of
its root disk. An image is a 7.2 GiB file, about 3.4 GiB on disk with the storage's compression.

| What | Size |
|---|---|
| Build and test instances (`infrastructure/frigate.yml`) | 2 cores, 4096 MiB |
| Root disk (`rootDiskGiB`) | 16 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (42 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| `storage.quota` in the site config | At least `90G` (worked out, not tested), which is enough for five images even uncompressed: 5 × 7.2 GiB of images, about 2 GiB of Debian parent images and the 42 GiB a build needs free make 80 GiB, and the rest is for logs, an older image a guest still runs and the recycle bin, which a build empties early when it needs the room. Five is `lifecycle.keep`'s default; this tree keeps 3. The default quota, `50G`, runs out once three compressed images are kept, or two uncompressed: under 42 GiB is then free, and every later build is refused. More if the tree has other recipes. `pvebakery storage` applies a change |
| Disk storage (`storage.disk`) | The build and test instances' root disks, and the guest's 16 GiB root disk (plus the previous one, kept for rollback) and 16 GiB data volume; with `replicate: true`, a replica of both on every other node |
| Guest (`launch-templates/frigate.yml`) | 4 cores, 4096 MiB, a 16 GiB data volume; more of each with more cameras |
