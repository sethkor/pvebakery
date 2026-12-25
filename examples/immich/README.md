# immich (VM)

[Immich](https://immich.app/), the self-hosted photo and video library, as a VM image: its official container images
under Docker Compose in a Debian 13 VM. Built from a recipe and tested before it's published. The guest keeps its
identity, with the database and the photos on a data volume, so a new release or a Debian security fix replaces the
whole root disk and loses neither. Before a newer Immich release first touches the database, the guest dumps it. A
complete tree of its own.

OS: Debian 13 (the genericcloud image); not built on Ubuntu.

> **Not built on a real cluster yet.** `pvebakery check` and the repository's tests pass on this tree, but no image has
> been built from it, so its own test phase has never run, and neither the [upgrade and rollback](#updates) steps nor
> [NFS](#photos-on-nfs) nor [moving a library in](#moving-an-existing-library-in) has been tried. Try them on a copy
> before you trust it with your only photos.

| File | What |
|---|---|
| `components/immich/1.0.0.yml` | Docker Engine and Compose from Debian's packages; the release's own `docker-compose.yml`, checked by sha256; the four images it names, pulled by the digests the recipe pins; a systemd unit. Its validate phase checks that the release's file names those images and no others, and that the merged configuration keeps everything on the data volume. Its test phase starts the real unit on a stand-in volume, makes a user, forces an upgrade's dump, restores it and logs in again, and checks that a failed restore puts the database back and that a failed dump keeps the server down |
| `components/immich/1.0.0/docker-compose.override.yml` | What the image changes in the release's file: images by digest and never pulled, state on the data volume, the password from a file, logs to the journal |
| `recipes/immich/1.0.0.yml` | `kind: vm`, parent the Debian 13 genericcloud image, Immich 4.0.1 with its Compose file's sha256 and the four digests, a 16 GiB root disk (the images are 1.2 GiB to download) |
| `infrastructure/immich.yml` | As `hello`'s `default.yml`, with 6 GiB of memory. Its build instances need HTTPS to `github.com` and its downloads (`release-assets.githubusercontent.com`), `ghcr.io` and its blob storage (`pkg-containers.githubusercontent.com`), and Docker Hub |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/immich.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/immich.yml` | A `same-identity` VM, 9096, 4 cores, 8192 MiB; a 100 GiB data volume on `/var/lib/immich`; the secret `immich-db-password`; refreshed between 03:00 and 05:00; HA and replication off |

Beside the component, in `components/immich/1.0.0/`: `immich.service`, the unit; `immich-db`, the dump before an
upgrade, the dumps by hand and the restore; `immich-check`, the health checks (`image` for the baked one, `running` for
the launch's).

## First launch

1. Make the database password, letters and digits only, in the site config's `secrets.dir`:
   `openssl rand -hex 24 > /etc/pve/priv/pvebakery/secrets/immich-db-password` with the default one. Nobody types it.
2. Set `dataVolume.sizeGiB` ([the data volume](#the-data-volume)), then build and launch.
3. Open `http://<the guest's address>:2283` and make the administrator's account at once: until you do, anyone who can
   reach the page can.

Port 2283 is plain HTTP. For use outside your network, put a reverse proxy with TLS in front.

The machine learning container downloads its models from Hugging Face the first time it needs them, then keeps them on
the data volume. That's the only download a running guest makes for itself; the container images are all baked in.

## The data volume

Everything Immich keeps is under `/var/lib/immich`:

| Directory | What |
|---|---|
| `library` | The photos and videos, thumbnails, transcoded videos, and Immich's own nightly database dumps (`library/backups`) |
| `postgres` | The database |
| `dumps` | The dumps made before an upgrade (the newest 5 of each kind), and any you make by hand (never deleted) |
| `model-cache`, `cache` | The machine learning models, and the server's cache |
| `release`, `newer` | The Immich release that last used the database, and a newer one that did before it was rolled back |
| `restoring` | Only while a restore works: where it put the database it replaces |

The job queue isn't kept: a refresh or a restart in the middle of an import loses the queued jobs. Run the missing ones
from Administration, Job Queues.

To size it, start from your photos and videos as they are and how much they grow in a year. Add 10-20% for thumbnails
and transcoded video and 1-3 GB for the database ([Immich's
requirements](https://docs.immich.app/install/requirements)), then room for a few dumps. The 100 GiB here is only a
place to start. pvebakery reads `sizeGiB` once, when it makes the volume. To grow it later, on the node:

```sh
qm disk resize 9096 scsi1 +100G
qm guest exec 9096 -- resize2fs /dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1
```

`ha` and `replicate` are off because replication copies the volume to every other node. If they all have room for it,
set both to `true`: HA then restarts the guest elsewhere if its node fails, with up to one replication interval lost.

### Photos on NFS

The photos can live on an NFS server instead. The database stays on the data volume either way: Immich says never to
put it on a network share. Do this before the first launch. On a guest that has run already, stop Immich and copy all
of `library`, hidden files too, to the export first: Immich refuses to start when the files it left there are missing.

1. Export a directory over NFSv4 to the guest's address, with `no_root_squash`: Immich writes as root.
2. In the launch template's `files`, set `IMMICH_NFS=nas.example.com:/export/immich`, then `pvebakery refresh immich`.
3. On a guest that runs already, restart the unit, which reads the file only when it starts:
   `qm guest exec 9096 --timeout 0 -- systemctl restart immich`.

On a guest that has run already, do it when no new image is waiting: run `pvebakery refresh immich` before you start,
and finish outside the refresh window. With a new image waiting, step 2 replaces the root disk as well, and if that
image then fails, the old root disk comes back with the old setting: Immich runs on the old `library`, without what
was uploaded to the new one. If the last upgrade failed, [pin the image that runs](#when-an-upgrade-fails) first.

To change to another export, do the same. To go back to the data volume, stop Immich, unmount the export (`umount
/var/lib/immich/library` in the guest), copy it all from the export into `library`, and empty `IMMICH_NFS` in step 2.

At every start the unit unmounts what's on `library` and mounts the export that's set, before it starts anything. If
it can't do either, Immich stays down and the unit keeps trying, and a refresh meanwhile fails and puts the old root
disk back. If the old server is gone for good, the unmount may hang instead: after step 2, restart the guest rather
than the unit.

## The database password

PostgreSQL stores the password when it makes the database, at the first launch. Every refresh writes the secret into
the guest again, so as long as the file is unchanged nothing happens. **A changed file doesn't change the database's
password.** With the default `secretRotation: notify`, pvebakery only tells you that the secret changed; the next
refresh would start the new root disk with a password the database refuses, fail its health check and put the old
root disk, with the old password, back.

To change it, on the node that runs the guest, all in one go, since Immich can't open new connections between the second
step and the last. The password goes from the file to the guest on standard input, never on a command line:

1. Write the new one, letters and digits only, over the old: `openssl rand -hex 24 > "$f"`, with
   `f=/etc/pve/priv/pvebakery/secrets/immich-db-password` (the default `secrets.dir`) set in the shell first.
2. Give it to the database:

   ```sh
   { printf "ALTER USER postgres PASSWORD '"; tr -d '\n' < "$f"; printf "';\n"; } |
     qm guest exec 9096 --pass-stdin 1 -- docker exec -i immich_postgres psql -U postgres -v ON_ERROR_STOP=1
   ```

   It should print `ALTER ROLE` and an `exitcode` of 0.
3. `pvebakery refresh immich`. If it fails, the old root disk is back with the old password, and Immich stays down on
   it. Give that one the new password too, and start Immich again:

   ```sh
   qm guest exec 9096 --pass-stdin 1 -- sh -c 'cat > /etc/pvebakery/secrets/immich-db-password' < "$f"
   qm guest exec 9096 --timeout 0 -- systemctl restart immich
   ```

## Updates

Immich updates by a new recipe version, never in the guest: `pull_policy: never` in the override, so a start only ever
uses the images baked in. For a new release:

1. Read its release notes for breaking changes, and update the phones' apps when it's a new major version.
2. Download its `docker-compose.yml` from the release page and take its sha256.
3. Get the index digests of `ghcr.io/immich-app/immich-server:v<version>`, `immich-machine-learning:v<version>` and the
   `postgres` tag the file names, from any machine with Docker: `docker buildx imagetools inspect <image>:<tag>`, the
   `Digest:` line. The `valkey` one is in the file.
4. Copy `recipes/immich/1.0.0.yml` to the next version with those, and point the pipeline at it. The daily run builds
   it, or `pvebakery run immich` does now; the build stops if the file names another image or another service. The
   refresh window moves the guest.

Debian, Docker Engine and Compose are updated with every rebuild, by themselves.

### The dump before an upgrade

At each start, before the server, `immich-db prepare` starts the database alone and compares this image's release with
the one that last used the database (`/var/lib/immich/release`):

- **A new database** (the first launch) or **the same release** (a reboot, a Debian rebuild): nothing to dump.
- **An older release**, or another database image: it dumps the database to
  `dumps/before-<new>-immich-db-backup-<time>-v<old>-pg<major>.sql.gz`, checks the file is complete, and only then
  records the new release and lets the server start. If the dump fails, the server doesn't start, no file is left, and
  the refresh fails and puts the old root disk back, with the database untouched.
- **A newer release** (a refresh that was rolled back): it starts as it is, and the log names the dump to restore. If
  you don't restore it and the upgrade is tried again, that dump is named `after-rollback-…`: it may hold a database the
  newer release has already changed. The `before-` one stays.

**The time limits.** The dump doesn't run in the launch command, which pvebakery stops after 120 seconds. The launch
command only starts the unit, and the health check waits: 12 tries of up to 45 seconds, 10 seconds apart, so **about 11
minutes** for the dump, the new release's migrations and the containers' own health checks together. These limits are
pvebakery's, not the launch template's. A database that needs longer can't be upgraded by a refresh: it fails, and the
old root disk comes back. To see how long yours takes, make a dump by hand while Immich runs:

```sh
time qm guest exec 9096 --timeout 0 -- immich-db dump
```

### When an upgrade fails

The old root disk is back and pvebakery has posted why. **The upgrade is tried again by itself**, though: pvebakery
holds back only the image that failed, and the next rebuild, for a Debian fix or after 30 days, is a new image of the
same release. So first:

1. Set the launch template's `pin:` to the image that runs now. `qm config 9096 --current` on the node names it in
   `description`, as `pvebakery-immich-1.0.0-3`, say; the pin is that with `.qcow2` after it. The guest then stays on
   that image, without Debian's fixes too.
2. See whether Immich answers. The data volume isn't rolled back, so if the new release got as far as migrating the
   database, the old one may not start: Immich doesn't support downgrades. If it doesn't answer, restore the dump, as
   below.
3. Once you know the cause, and the fix is in an image that's built (`pvebakery run immich`, with the pipeline pointed
   at the fixed recipe version), take the `pin:` out. The next refresh takes the newest image built.

If that will take a while, point the pipeline back at the old recipe version, run `pvebakery run immich`, and take the
`pin:` out once that has built its image: the newest image built is then the old release with Debian's fixes. In that
order: without the pin, or that newer image, the failed one is next again.

To restore the dump, on the node:

```sh
qm guest exec 9096 -- journalctl -u immich -n 50 --no-pager
qm guest exec 9096 -- ls -l /var/lib/immich/dumps
qm guest exec 9096 --timeout 0 -- immich-db restore /var/lib/immich/dumps/<file>
```

Take the last dump made while the old release still worked. After a first failure that's the newest
`before-<new>-…-v<old>-…`. If the upgrade has failed more than once, and Immich answered on the old release in between,
it's the newest `after-rollback-<new>-…-v<old>-…`: the `before-` one lacks everything added since. If Immich didn't
answer in between, the `after-rollback-` one holds a database the new release had already changed, so stay with `before-`.

`immich-db restore` stops Immich, moves the database aside (`postgres.before-restore-<time>`, delete it once you're
happy), loads the dump into a new one and starts Immich. Photos are never touched; one uploaded after the dump is still
in `library`, but Immich no longer knows it. If the restore fails, it puts the database back as it was and leaves Immich
stopped. If a power cut interrupts it, Immich stays down, and its log says how to put the database back.

### Back to an older release, or a new PostgreSQL

Two changes need the database moved out of the way first, because the image you're going to can't start on the one
that's there:

- **Back to the previous release after an upgrade that passed.** Its health check would fail on the migrated database.
- **A new major version of PostgreSQL** (19 here). The image refuses another version's database, and the refresh fails
  with the old root disk put back. Immich's `-upgrade` database images aren't used here: they would convert the
  database before anything could dump it.

1. Have the image ready, since a refresh only uses one that's built. To go back a release, it's the older image's file:
   set it as the launch template's `pin:`. For a new PostgreSQL, point the pipeline at the new recipe version and run
   `pvebakery run immich`, outside the refresh window (inside it, the guest is refreshed as soon as the image is built).
2. For a new PostgreSQL, stop Immich and make a dump: `qm guest exec 9096 --timeout 0 -- immich-db final-dump`. It stops
   the server first and leaves everything stopped, so nothing is uploaded that the dump doesn't have. To go back a
   release, only stop it: `qm guest exec 9096 --timeout 0 -- systemctl stop immich`. The dump is the `before-` one:
   what was added since is lost from Immich, though its files stay. Either way, note the file's full name for step 5.
3. `qm guest exec 9096 -- mv /var/lib/immich/postgres /var/lib/immich/postgres.old`
4. `pvebakery refresh immich`. It starts on a new, empty database, and until step 5 is done anyone who can
   reach the page can make the administrator's account. Do step 5 straight away: it replaces that database.
5. `qm guest exec 9096 --timeout 0 -- immich-db restore <the dump>`.

If step 4 fails, [pin the image that runs](#when-an-upgrade-fails), stop Immich, delete the new `postgres`, move
`postgres.old` back and start Immich. Delete any `before-` dump made since step 4 too: it's of the new, empty database.
After going back a release, the `pin:` stays until there's a release you want, or
the pipeline is back on the old one, as in that section.

## Backups

Two things to back up, and they belong together: the database knows the photos only by their file names.

- **A Proxmox VE backup of VM 9096** holds both, the data volume included, from one moment. With the photos on NFS it
  holds the database only: back up the NFS server too, after the VM.
- **Immich's own dumps** in `library/backups` (nightly, 14 kept, by default) cover the database, for a copy of
  `library` made any other way.

The dumps in `dumps` are for undoing an upgrade. They're on the same volume as the database, so they aren't a backup.

## Moving an existing library in

The old server must run the same Immich release as this image, or an older one from 2.5 on (a dump from before that
restores differently), with Immich's default database user, `postgres`: `immich-db restore` doesn't rename the owner in
a dump.

1. On the old server, stop Immich's own container, so nothing more is uploaded, and dump the database, which still
   runs. Then stop the rest (`docker compose stop`). The names are those of Immich's own Compose file; run it as root:

   ```sh
   docker stop immich_server
   docker exec immich_postgres pg_dump --clean --if-exists --dbname=immich --username=postgres |
     gzip > <the old UPLOAD_LOCATION>/backups/moving.sql.gz
   ```

2. Launch this guest, and stop Immich in it: `qm guest exec 9096 --timeout 0 -- systemctl stop immich`.
3. Copy everything in the old `UPLOAD_LOCATION`, hidden files too, into `/var/lib/immich/library`. The image has no SSH
   key of yours: use whatever you use to reach your guests, or the node's console.
4. `qm guest exec 9096 --timeout 0 -- immich-db restore /var/lib/immich/library/backups/moving.sql.gz`. It refuses
   a dump that isn't complete. Immich starts, and migrates the database if the old release was older.

Keep the old server until you've seen your photos here. The old database directory isn't copied, whatever its
PostgreSQL version: the dump replaces it. External libraries aren't covered: this image mounts none.

The paths under `/etc/pvebakery` (the secret, in the override and `immich-db`, and the unit's optional environment
file) are the site config's `guest.config_dir` default, and the component's `/tmp/pvebakery-components/immich/` paths
are `naming.component_dir`'s: a site that changes either edits those lines too.

## Minimum requirements

Not measured yet: what this tree sets, and what [Immich asks for](https://docs.immich.app/install/requirements): at
least 2 cores and 6 GB of memory, 4 cores and 8 GB recommended.

| What | Size |
|---|---|
| Build and test instances (`infrastructure/immich.yml`) | 2 cores, 6144 MiB |
| Root disk (`rootDiskGiB`) | 16 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (42 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | The build and test instances' root disks, and the guest's 16 GiB root disk (plus the previous one, kept for rollback) and 100 GiB data volume; with `replicate: true`, a replica of both on every other node |
| Guest (`launch-templates/immich.yml`) | 4 cores, 8192 MiB, a 100 GiB data volume or what your library needs |
