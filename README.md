# pvebakery

[![CI](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml/badge.svg)](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sethkor/pvebakery/badge)](https://scorecard.dev/viewer/?uri=github.com/sethkor/pvebakery)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18146/badge)](https://www.bestpractices.dev/projects/18146)
[![Release](https://img.shields.io/github/v/release/sethkor/pvebakery)](https://github.com/sethkor/pvebakery/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

An image pipeline for Proxmox VE, modelled on EC2 Image Builder: declare components, recipes and pipelines in YAML,
and pvebakery builds, tests and distributes VM and container images across your cluster, then refreshes the guests
that run them, keeping their identity. Rebuild, don't patch. The [examples](examples/) are complete trees, some for
real workloads, such as [Home Assistant](examples/home-assistant/) in Docker on a VM, with its `/config` on a data
volume, and a self-hosted GitHub Actions runner.

> Status: 0.x. The site config and behaviour may change between releases, so read each release's
> [upgrade notes](docs/config.md#upgrading) before upgrading. Each release is a signed tag on the
> [releases page](https://github.com/sethkor/pvebakery/releases), and only the latest is supported
> ([Support](#support)). To see it work on one node: [Try it](#try-it).

## Why

A Proxmox VE guest that's patched in place drifts: each one ends up a little different from the last, and nobody
can say exactly what is on it. Cloud platforms solved this with immutable images: you change the recipe, build a
new image, test it, and replace the instance. Proxmox VE has templates and clones, but no pipeline around them.

pvebakery is that pipeline, as one small tool that runs on the nodes themselves:

```mermaid
flowchart LR
  T["Tree (git)<br/>components, recipes,<br/>pipelines, launch templates"] --> C["check<br/>validate everything"]
  S["Sources<br/>parent images, apt indexes,<br/>releases, security fixes"] --> P
  C --> P["plan<br/>what is due<br/>(the daily run)"]
  P --> B["build<br/>VM or container,<br/>build + validate phases,<br/>seal, baseline"]
  B --> X["test instance<br/>test phases, health checks,<br/>CVE scan"]
  X --> D["distribute<br/>every node, checksums,<br/>keep newest N"]
  D --> R["refresh guests<br/>same VMID, MAC, HA,<br/>put back on failure"]
```

- **Declarative.** Everything is YAML in a git tree. `pvebakery check` validates the whole tree and its
  cross-references, and refuses unknown keys.
- **Reproducible.** A recipe names its parent and the dependency sources it resolves (and may pin a version), and
  each image's manifest records the exact versions and checksums that went into it.
- **Tested before it ships.** A fresh instance from the exported image runs the test phases and health checks
  before the image is published, and records a CVE scan (its counts, or unknown when the scan can't tell, never a
  zero it didn't measure). The integrity baseline is taken from the sealed build.
- **Rebuild, not patch.** When a parent or a dependency has a security fix, the pipeline is due; guests are
  refreshed from the new image rather than upgraded in place. Nothing in an image updates itself: the build takes
  out, on Debian and Ubuntu, apt's timers and unattended-upgrades (on Ubuntu also Canonical's news, Pro and
  firmware-metadata timers, and snapd unless the recipe keeps it, `keepSnapd`); on AlmaLinux and Rocky Linux,
  dnf-automatic's and dnf-makecache's timers and PackageKit's offline update; on Alpine, `apk-cron`'s daily upgrade
  where it's installed.
  A recipe can keep what its parent ships instead (`keepAutoUpdates: true`, [tree.md](docs/tree.md#recipes)); its
  guests then drift from their baseline.
- **Same identity.** A refresh can swap a guest's root disk or root filesystem in place, keeping its VMID, MAC,
  HA rule and replication, and puts the old one back if the new one fails its health check.
- **Nothing extra to run.** Python 3 and PyYAML on the nodes, state in the cluster filesystem, systemd timers that
  `install.sh` sets up. No controller VM, no database, no agent in the guests beyond the QEMU guest agent.

What pvebakery does and doesn't protect against: [docs/threat-model.md](docs/threat-model.md).

**pvebakery or Packer?** Packer's Proxmox builders make a VM template and stop there. pvebakery also builds
containers, tests a fresh instance from the exported image, copies it to every online node, prunes old builds and
refreshes the guests that run it, but only on Proxmox VE, and it runs on the nodes as root. If you build for more than
one platform, or only want a golden template, Packer is simpler. The comparison:
[docs/design.md](docs/design.md#packer-and-pvebakery).

## Concepts

If you know EC2 Image Builder, you know pvebakery. The terms map one to one where they can:

| EC2 Image Builder | pvebakery | What it is |
|---|---|---|
| Component (AWSTOE document) | `components/<name>/<x.y.z>.yml` | Steps in AWSTOE format: phases `build`, `validate`, `test`; actions `ExecuteBash`, `CreateFile`, `CreateFolder`, `SetFilePermissions`, `Reboot`; `{{ param }}` placeholders. An optional sibling directory holds files to upload, as S3 would |
| Image recipe | `recipes/<name>/<x.y.z>.yml` | `kind: vm` or `lxc`, a parent image, ordered components with parameters, root disk size |
| Base image | Parent | A Debian 13, Ubuntu 24.04, Ubuntu 26.04, AlmaLinux 10, Rocky Linux 10 or Alpine cloud image (VMs) or Proxmox VE template (containers), downloaded and verified against its published checksums (signed ones checked against the distribution's pinned key) |
| Infrastructure configuration | `infrastructure/<name>.yml` | Where and how a build runs: the build node, cores and memory, a VMID range, the network |
| Distribution configuration | `distribution/<name>.yml` | How many versions to keep. Every image goes to every online node: nodes are the regions |
| Image pipeline | `pipelines/<name>.yml` | A recipe version, its infrastructure and distribution, and when the daily run starts it |
| Image (AMI) | `<prefix>-<recipe>-<x.y.z>-<build>.qcow2` or `.tar.zst`, plus a JSON manifest | The built, tested artefact on every node's image storage |
| Launch template | `launch-templates/<guest>.yml` | Everything about a guest that isn't in the image: VMIDs, node, size, network, secrets, files, health check, HA, replication, refresh window and idle check |
| Instance refresh (Auto Scaling) | `pvebakery refresh` | Replace running guests with the new image: `two-slots`, `same-identity`, `warm-pool` or `template` |
| User data / run command | `files`, `launchCommand`, launch hook | Files written into a guest at each launch; a command a VM runs after each start; and, for a same-identity container, a script run as root on its node after each start, for what only the cluster may hold |
| (no equivalent) | Dependency source | Where versions are resolved from (parent indexes, apt indexes, GitHub releases, security indexes), so a new version or a security fix makes a pipeline due |
| (no equivalent) | Integrity baseline | Checksums of every file under `/usr`, `/etc`, `/boot` and `/opt` in the image, recorded at build, so an audit you run can compare a guest with its image |

The lifecycle, each strategy and the state pvebakery keeps: [docs/design.md](docs/design.md). Every key of the
tree: [docs/tree.md](docs/tree.md).

## Requirements

- **A Proxmox VE 9 cluster** (one node works). pvebakery drives `qm`, `pct` and `pvesh` on the nodes, and keeps its
  state in the cluster filesystem (`/etc/pve`), so it needs quorum to change anything.
- **ZFS** on every node, for two things pvebakery needs. Its disk storage (`storage.disk`, a `zfspool`) holds the
  build and test instances' and the guests' disks: export reads an instance's zvol or subvolume directly, and a
  guest's volumes are ZFS ones (a container's root filesystem and data volume are datasets). Its image store
  (`storage.dataset`) is a ZFS dataset, and every online node gets every image. Replication is optional: pvebakery
  sets up Proxmox storage replication only for guests whose launch template says `replicate: true` (which `ha: true`
  needs). Such a guest is copied to every other online node, so then every node needs the same `disk` storage, even
  one that runs no replicated guest; with no such guests, pvebakery sets up no replication.
- **Debian 13, Ubuntu 24.04, Ubuntu 26.04, AlmaLinux 10, Rocky Linux 10 and Alpine parents, amd64 only.** Images
  are built
  from Debian 13 (the cloud image for VMs, the Proxmox VE standard template for containers), Ubuntu 24.04 LTS or 26.04
  LTS (the same two for each: its cloud image and Proxmox VE's Ubuntu standard template), AlmaLinux 10 (its
  GenericCloud image and Proxmox VE's `almalinux-10-default` template), Rocky Linux 10 (its GenericCloud Base image
  and Proxmox VE's `rockylinux-10-default` template) or Alpine (its 3.25 cloud-init image, and Proxmox VE's
  `alpine-3.24-default` template, as Proxmox has no 3.25 one yet). Each parent names its security index and its CVE
  scanner: for
  both Debian parents these are Debian's (the `trixie-security` index and `debsecan`); the Ubuntu parents use
  Ubuntu's (each release's own index, `noble-security` for 24.04 and `resolute-security` for 26.04, and Canonical's
  security notices evaluated with OpenSCAP's `oscap`, which needs test instances of at least 2048 MiB: `check`
  refuses less for a VM and warns for a container); both AlmaLinux parents use AlmaLinux's (BaseOS's and
  AppStream's advisories, and its ALSA OVAL with `oscap`); both Rocky Linux parents use Rocky Linux's (BaseOS's and
  AppStream's advisories, and, as Rocky publishes no OVAL for release 10, the test instance's own `dnf updateinfo`,
  which counts CVEs and their severity but can't tell which are remotely exploitable); both Alpine parents use
  Alpine's secdb, each its own release's (main and community), and match the test instance's installed packages
  against it (`alpine-secdb`), which counts CVEs but has no severity at all.
- **Root SSH between nodes**, as a standard Proxmox VE cluster sets up, with host keys pinned by the cluster's
  `ssh_known_hosts`: images are copied to every node over it.
- **Outbound network:** every node downloads its parents (`cloud.debian.org` and, for an Ubuntu VM recipe,
  `cloud-images.ubuntu.com`, for an AlmaLinux one `repo.almalinux.org`, for a Rocky Linux one `dl.rockylinux.org`,
  for an Alpine one `dl-cdn.alpinelinux.org`, which the runner also downloads it from first to check its signature,
  over HTTPS; container templates through Proxmox's own `pveam`); the runner resolves the sources (each parent's
  security index: Debian's on `deb.debian.org`, Ubuntu's on `security.ubuntu.com`, AlmaLinux's on
  `repo.almalinux.org`, Rocky Linux's on `dl.rockylinux.org`, Alpine's on `secdb.alpinelinux.org` with its
  `APKINDEX` from `dl-cdn.alpinelinux.org`, all over HTTPS; `api.github.com` and the apt indexes your `sources`
  name); the build
  instances reach their distribution's mirrors (Debian's, Ubuntu's `archive.ubuntu.com` and `security.ubuntu.com`, or
  AlmaLinux's and Rocky Linux's mirrors, which dnf picks from `mirrors.almalinux.org` and `mirrors.rockylinux.org`,
  or Alpine's, `dl-cdn.alpinelinux.org`) and
  whatever your components download; and the test instances reach their distribution's mirrors, and for the CVE scan
  Debian's security tracker (`debsecan`, a Debian parent), `security-metadata.canonical.com` (Canonical's OVAL, an
  Ubuntu parent) or `security.almalinux.org` (AlmaLinux's OVAL, an AlmaLinux parent), the last two over HTTPS; a Rocky
  Linux parent's scan needs only its mirrors, and an Alpine parent's has the runner read `secdb.alpinelinux.org` over
  HTTPS.
- **One runner:** the site config names the node that builds, distributes and refreshes (`runner.node`), or a command
  that says which one it is (`runner.check`). With neither, nothing runs.
- Python 3.11 or later and `python3-yaml` on the nodes: Proxmox VE 9 comes with Python 3.13, and `install.sh` installs
  `python3-yaml` from Debian if it's missing. `sqv` (`/usr/bin/sqv`), which checks the Ubuntu, AlmaLinux and Rocky Linux
  cloud images' signed checksum files and the Alpine cloud image's own signature, comes with Proxmox VE 9 (apt and `pveam` use it), and `install.sh` installs it
  from Debian if it's missing.

## Why it runs as root

pvebakery does root-level work on every node, so it runs as root there. Each need, and what uses it:

| Need | Used by |
|---|---|
| **`pct exec`** into a container: its build steps, its baseline and its CVE scan. The Proxmox API has no way to run a command in a container | `run`, `refresh` |
| **Writing into a container's mapped root filesystem** before its first start: its host keys, its secrets and the launch template's `files`, as the container's mapped root. A host-root file operation | `refresh` |
| **Local `pvesh`**: creating, configuring and destroying guests, guest agent calls, storage. On a node `pvesh` runs only as root | `storage`, `cache`, `run`, `distribute`, `refresh` |
| **Root SSH to the other nodes**, the cluster's own, to run `qm`, `pct`, a new guest's `pvesh` create and file copies there, and to ask whether a job there still runs (its boot ID and `/proc/<pid>/stat`, read only) | `storage`, `cache`, `run` (a build node that isn't the runner), `distribute`, `refresh`; only to ask about a job: `restore-image`, `purge`, `run --dry-run`, `summary` |
| **ZFS**: creating its datasets and setting their quota and properties | `storage` |
| **systemd**: writing its own units and timers, and starting them | `units`, the daily run |
| **Writing the site config into `/etc/pve`**, where only root can write, once at setup | `init` |
| **Secrets and state in `/etc/pve/priv`**, where Proxmox keeps the cluster's secrets, readable only by root by design: guests' secrets, holds, back-offs and run records, and the lock for changing them (a directory in `/etc/pve/priv/lock`) | `run`, `refresh`, `distribute`, `restore-image`, `cache`, the daily run |

**What was considered instead:**

- An unprivileged program with a small root helper of fixed verbs. The helper's verbs would end up about as wide as
  pvebakery itself, since its job is creating guests, writing into their filesystems and managing storage.
- An API token instead of root. It can't run commands in a container at all, and to do the rest it would need
  near-root privileges anyway: allocating and configuring every guest, allocating storage, and the guest agent's
  unrestricted commands.

**What limits it instead:** a pinned release, checked against its tarball's sha256 before it's installed
([Install](#install)); its own ZFS dataset, with a quota; its own VMID range for builds; guests it manages marked
with tags, and nothing untagged touched by a refresh or a cleanup; secrets in `/etc/pve/priv`. What it trusts and
what it doesn't defend against: the [threat model](docs/threat-model.md).

## Commands

| Command | Where | What |
|---|---|---|
| `pvebakery init [--example NAME] [--as-shipped] [--ignore-legacy] [--no-storage] [--dry-run]` | the node to be the runner, as root, once after install | Write the site config from [examples/pvebakery.yaml](examples/pvebakery.yaml) with this node as `runner.node`; with `--example`, copy that example's tree to the config's `tree` path with its launch templates' `node: node1` set to this node (`hello` and `hello-ct` without their Ubuntu, AlmaLinux, Rocky Linux and Alpine recipes and pipelines, `hello` without the fixed-address `hello-same`; `--as-shipped` keeps every file); then `check`, `storage` and `cache` (`--no-storage`: `check` only). A stand-in node an example leaves (`github-actions-runner`'s `node2` row), or this node named twice in one launch template, is printed as a note, to fix by hand. It never writes over a site config, on a host without `/etc/pve`, into a cluster where pvebakery has state already (in the default `state.dir`, or with `--ignore-legacy` the older config's), beside the older `/etc/pvebakery/pvebakery.yaml` (unless `--ignore-legacy`) or into a tree path that isn't empty; the config goes into `/etc/pve`, so the cluster must be quorate. `--dry-run` says what it would write and run |
| `pvebakery check` | anywhere | Validate every document of the tree and its cross-references |
| `pvebakery run --dry-run [PIPELINE ...]` | a node | What each pipeline would build and why, which jobs run and which [wait for a lock](docs/design.md#waiting-for-the-run-lock); builds nothing |
| `pvebakery storage` | the runner, as root | The datasets and the Proxmox storage on every online node: run it once, first |
| `pvebakery cache` | the runner, as root | Every recipe's newest parent on every online node |
| `pvebakery run PIPELINE` | the runner, as root | Build and test one image now (the daily run starts this as a unit) |
| `pvebakery distribute` | the runner, as root | Every published image on every online node; old builds pruned (never one pinned or still run, nor, with `hooks.archive` set, one the archive hasn't taken), the runner's into a recycle bin for `recycleDays` (default 7); every parent build `cache` recorded (`parents.json`) of a parent no recipe names deleted |
| `pvebakery restore-image IMAGE` | the runner, as root | An image the lifecycle archived (`hooks.archive`) fetched back by `hooks.restore`, checked against its manifest (sha512, and the baseline's sha256), into this node's storage, to pin again ([design](docs/design.md#the-archive)) |
| `pvebakery refresh [GUEST ...]` | the runner, as root | Guests onto their target image; a guest named is refreshed outside its window, a hold on it released, and a changed or removed secret applied. A container named that differs from its launch template only in [cores, memory, swap or CPU weight](docs/tree.md#a-containers-size) gets them while it runs; the scheduled run does the same by itself, in the guest's refresh window. A guest whose [`idleCheck`](docs/tree.md#two-slots-and-same-identity) says it's busy isn't refreshed, named or not (a container's size alone is set without asking); `--force` with names skips that check. Exit 0, 1 if a refresh failed, or 3 if none failed but a guest named was busy and left as it was (stderr names it). With no names (the scheduled run), each guest's secrets are also checked as its [`secretRotation`](docs/config.md#secret-rotation) says, and `auto` can swap a guest onto the same image. An [`onDemand`](docs/tree.md#on-demand-guests) guest is left alone by the run with no names; named, it's always swapped onto a fresh root disk and started |
| `pvebakery daily` / `summary` | every node (timers) | The daily run and the weekly summary; on any node but the runner they exit quietly. The summary names each node on another pvebakery release than the runner's ([release skew](docs/design.md#release-skew)) |
| `pvebakery sources` | a node | Resolve every dependency source now, as JSON |
| `pvebakery secret-source test SOURCE REF` | each node that can be the runner, as root | Read one ref from a secret source as a refresh would, and say how it went, never the value ([config.md](docs/config.md#secrets)) |
| `pvebakery secret-source set-credential SOURCE [--file NAME]` | any one node, as root | Write a source's credential into `/etc/pve/priv/pvebakery/sources/` (every node at once), from a prompt that doesn't echo or from stdin, never shown ([secret-sources.md](docs/secret-sources.md#setting-one-up)) |
| `pvebakery secret-source check [SOURCE ...] [--ref SOURCE=REF ...]` | any node, as root | On each node that can be the runner, over the cluster's root SSH: each source's provider CLI and its version, whether its credential is readable, and a test ref's read, never a value ([secret-sources.md](docs/secret-sources.md#setting-one-up)) |
| `pvebakery secrets status [GUEST] [--recorded]` | a node that can be the runner, as root (`--recorded`: any node) | Each guest's secrets and whether it has the current value (`current`, `changed`, `removed`, `unknown`), never a value; `--recorded` reads no source ([config.md](docs/config.md#secret-rotation)) |
| `pvebakery notify [--alert] TEXT` | any node, as root | Post TEXT through `notify.backend` and print it on stderr, as the jobs do (`--alert`: as an alert); exit 1 if it didn't go. A refresh's re-apply unit runs it when the after-readback hook stays busy or fails |
| `pvebakery units DIR` | a node | Write the systemd units, named for `naming.unit_prefix` (`install.sh` runs it) |
| `pvebakery install-nodes [NODE ...] [--all-nodes] [--with-op \| --rollback X.Y.Z \| --uninstall]` | a node, as root | This node's release onto the cluster's other online nodes that have none or an older one, over the cluster's root SSH, after asking (`NODE`: only those, without asking; `--all-nodes`: every one, without; `--with-op`: 1Password's `op` on each too; `--rollback`: instead, that older release, from `/usr/local/lib/pvebakery`, onto the nodes on a newer one; `--uninstall`: instead, each node's own `install.sh --uninstall`); `install.sh` runs it, and `install.sh --rollback` and `--uninstall` ([docs/install.md](docs/install.md#rolling-back), [uninstalling](docs/install.md#uninstalling)) |
| `pvebakery purge [--storage] [--state] [--yes]` | any node, as root | What pvebakery made beside its software, removed: `--storage`, the `pvebakery` Proxmox storage, then each online node's dataset with every image in it (refused while a guest's config names the storage, another storage is inside the dataset, or an image job runs); `--state`, `/etc/pve/priv/pvebakery` (the state, the records, the secrets guests were given and the secret sources' credentials), and only the files pvebakery writes in a directory the site config set elsewhere. Storage first, each after asking (`--yes`: without). Never a guest or its disks, the site config, the tree or the software ([docs/install.md](docs/install.md#removing-the-storage-and-the-state)) |

`pvebakery --help` lists them with their options, and `--version` says the release.

## Try it

This builds the `hello` example on one node: a small Debian 13 VM image that serves a one-line page. You launch a
guest from it, then change the image and move the guest onto the new one. CI runs these blocks, line by line, against
the test suite's stand-in Proxmox VE (`tests/test_walkthrough.py`, whose header says what it stands in for), so they
don't go stale.

You need one Proxmox VE 9 node installed on ZFS, with the pool `rpool` and the storage `local-zfs` that the installer's
ZFS option sets up, and:

- the bridge `vmbr0`, with DHCP and a way out to the internet: the build and test instances and the guest take their
  address from DHCP, and the node and the instances download from Debian;
- VMIDs 9001, 9002 and 9900 to 9999 free;
- about 35 GiB free in the pool: `run` wants 18 GiB free in pvebakery's dataset before it builds (10 GiB plus twice
  the recipe's 4 GiB root disk), and `local-zfs` holds 4 GiB each for the build instance, the test instance and the
  guest's two slots (16 GiB); [examples/hello](examples/hello/README.md#minimum-requirements) has the details.

Run everything as root on the node.

**1. Install** a release, as [Install](#install) says in its first block. Its timers are on, but they do nothing until
step 2 writes the site config; after that, the daily run at 02:15 and 03:00 builds `hello` when it's due, as step 3
does by hand.

**2. The site config, the tree and the parent image.** `init` writes the site config,
`/etc/pve/pvebakery/pvebakery.yaml`, from the release's example with this node as the runner; it's in the cluster
filesystem, so every node reads it. `--example hello` copies the `hello` tree to the config's `tree`,
`/etc/pvebakery/tree`, with this node as the guest's node. The tree drops what this walkthrough doesn't use: the
Ubuntu, AlmaLinux, Rocky Linux and Alpine recipes and pipelines (and the component version only the Alpine one uses),
and the `hello-same` guest, which needs a fixed address on your network.

```sh
pvebakery init --example hello
```

Then it runs three commands. `check` validates the tree and prints `ok:` with what it holds, or every problem it
finds, one line each. `storage` makes the `rpool/pvebakery` datasets and adds the `pvebakery` storage. `cache`
downloads the Debian 13 cloud image and checks it against Debian's checksums. A step that fails stops `init`, with
the config and tree in place, and it names the commands left to run. The one exception: when `storage` sets up this
node but fails on another, `init` still runs `cache`, then fails and says to run `storage` again (and `cache`, if it
failed too). `init` never writes over a site config or into a tree that isn't empty; `--dry-run` says what it would
write and run, and does neither.

**3. Build and launch.** `run` builds the image in a build instance, tests a fresh instance made from it, and copies
it to every node. A build then refreshes the guests of its recipe, so it launches `hello`: VM 9001, from the new
image. Its page is on port 8080 (`curl http://<its address>:8080/` says `hello from pvebakery`); the VM's summary in
the web UI shows its address.

```sh
pvebakery run hello
```

**4. Change the component and rebuild.** A component or recipe version is never edited once it's built: a change is a
new version. Add the component's `1.0.1`, which serves the page on port 8081, a recipe `1.0.1` that uses it, point the
pipeline at that recipe, and build again.

```sh
cd /etc/pvebakery/tree
sed 's/8080/8081/' components/hello/1.0.0.yml > components/hello/1.0.1.yml
sed 's/version: 1.0.0/version: 1.0.1/' recipes/hello/1.0.0.yml > recipes/hello/1.0.1.yml
sed -i 's|recipe: hello/1.0.0|recipe: hello/1.0.1|' pipelines/hello.yml
pvebakery check
pvebakery run hello
```

`hello` is a `two-slots` guest, so the build's refresh starts VM 9002 from the new image and, once it's healthy, stops
9001 and keeps it for rollback. The page is now on port 8081, at 9002's address: a new slot has a new MAC, so it may
get another address from DHCP.

**5. Refresh.** The build has refreshed `hello` already. `refresh` does it by hand, for when a guest was skipped or its
launch template changed; here it finds `hello` up to date.

```sh
pvebakery refresh hello
```

From here, [examples/](examples/) has more trees, among them `hello-ct` (a container), a GitHub Actions runner image,
AdGuard Home and Pi-hole, Home Assistant, Immich, Claude Code's Remote Control server, refreshed only when idle, and a
throwaway nested Proxmox VE test node: [examples/README.md](examples/README.md) lists them all with what each shows.
Each passes `pvebakery check` with [examples/pvebakery.yaml](examples/pvebakery.yaml).
The timers are on already: from here the daily run builds `hello` when it's due.

**6. Tear it down.** When you're done, this removes what the walkthrough made: the guest's two VMs and their disks,
then pvebakery's storage, with its datasets and the images in them, and its state (`purge`:
[Removing the storage and the state](docs/install.md#removing-the-storage-and-the-state)), then the site config and
the tree. `purge` reads the site config, so it goes first; it refuses while a build or a refresh runs, and `--yes`
skips its questions. `qm stop` stops the running slot, 9002 here; if a later daily build has moved `hello` back
to 9001, stop that one instead.

```sh
qm stop 9002
qm destroy 9001 --purge
qm destroy 9002 --purge
pvebakery purge --storage --state --yes
rm /etc/pve/pvebakery/pvebakery.yaml
rm -r /etc/pvebakery/tree
```

With neither a site config nor any state, the timers do nothing again. (With the config gone but the state still there,
without the `purge` above, their runs fail: pvebakery takes the config for lost.) To remove pvebakery itself, its
timers and every release on each node, run `/usr/local/lib/pvebakery/current/install.sh --uninstall`
([Uninstalling](docs/install.md#uninstalling)).

## Install

On **one node**, as root, from a pinned release: the version and the tarball's sha256 from the
[releases page](https://github.com/sethkor/pvebakery/releases) (each release's notes and its `SHA256SUMS`).

```sh
v=X.Y.Z sha=<the release's sha256>
curl -fLO https://github.com/sethkor/pvebakery/releases/download/v$v/pvebakery-v$v.tar.gz
echo "$sha  pvebakery-v$v.tar.gz" | sha256sum -c
tar -xzf pvebakery-v$v.tar.gz && pvebakery-v$v/install.sh
```

`install.sh` installs pvebakery on this node, then lists the cluster's other nodes and offers to install it on them
too. Its timers are on, but they do nothing until there's a site config. Running a newer release's `install.sh`
upgrades. What it installs and where, the other nodes, checking a release's provenance, upgrading, rolling back and
uninstalling:
[docs/install.md](docs/install.md).

Then, once:

1. **The site config**, as root on the node to be the runner (the node that builds and refreshes). If your tree is
   in place already, add `--no-storage`, so init stops after `check` and you can set your storage before step 4:

   ```sh
   pvebakery init
   ```

   It writes `/etc/pve/pvebakery/pvebakery.yaml` from [examples/pvebakery.yaml](examples/pvebakery.yaml), with this
   node as `runner.node`; it's in the cluster filesystem, so every node reads the same file. Set your storage in it
   ([docs/config.md](docs/config.md); [docs/install.md](docs/install.md#the-site-config) says when to run
   `install.sh` again). If the tree is there already, or with `--example hello` (an example tree copied onto this
   node to start from, as [Try it](#try-it) does), init then runs `check`, `storage` and `cache` (steps 2, 4 and 5)
   with the example's storage settings.
2. **The tree**, on every node, at the config's `tree` (default `/etc/pvebakery/tree`): your components, recipes,
   pipelines and launch templates, usually a git checkout ([docs/tree.md](docs/tree.md)). Validate it:
   `pvebakery check`.
3. **Secret sources**, only if guests take secrets from 1Password or AWS:
   [docs/install.md](docs/install.md#secret-sources).
4. **Storage**, on the runner, unless `init` ran it: `pvebakery storage` makes the ZFS datasets and the Proxmox
   storage on every node.
5. **Cache**, on the runner, unless `init` ran it: `pvebakery cache` fetches the parent images.
6. **Run**: `pvebakery run --dry-run` says what would build and why; `pvebakery run PIPELINE` builds one now.

From then on the daily timer builds what's due and refreshes the guests. `pvebakery --help` lists every command.

## Docs

- [Install](docs/install.md): what `install.sh` installs, the other nodes, provenance, secret sources, upgrading,
  rolling back and uninstalling
- [Design](docs/design.md): concepts, the build and refresh lifecycle, state, scheduling
- [Threat model](docs/threat-model.md): what pvebakery trusts, what it protects, and what it doesn't
- [Configuration](docs/config.md): the site config, `pvebakery.yaml`
- [Secret sources](docs/secret-sources.md): the reference wrappers for 1Password and AWS, and setting each up
- [Examples](examples/): hello (VM), hello-ct (container), a GitHub Actions runner image, labgate (container),
  adguard-home (container, one copy under HA, its configuration on a data volume),
  labgate-gateway (container, its keys from a secret source through a launch hook), claude-remote (VM, two slots
  with a data volume and an idle check), pve-nested (VM, a throwaway nested Proxmox VE test node, on demand),
  home-assistant (VM, Home Assistant in Docker with `/config` on a data volume), frigate (VM, the Frigate video
  recorder in Docker, with optional iGPU passthrough), pihole (two containers, refreshed at different times), immich
  (VM, the Immich photo library under Docker Compose, its database dumped before an upgrade), warm-pool (VMs, a
  dispatcher and one-shot workers rolled back after every job)

## Using pvebakery with AI tools

AI coding tools are often what writes a tree, and they don't know pvebakery: they guess at keys, edit a version that's
already built, or work around what the tree can't say. The skill in [skills/pvebakery](skills/pvebakery/SKILL.md) tells
them the tree's layout, the rules that are easy to get wrong, where secrets go, how to get from a request to a running
guest, and to run `pvebakery check` before a tree is pushed. It's one page in the [Agent Skills](https://agentskills.io) format, and a test
(`tests/test_skill.py`) holds it to the code: its small tree must pass `check`, and the commands, parents and
actions it names must be pvebakery's. It runs nothing itself, and pvebakery works the same without it.

With it, you can say:

> Build me an Ubuntu VM with Apache installed, serving a hello world page.

The tool reads your site config and tree, writes the component, recipe, pipeline and launch template, and runs
`pvebakery check`. Then it shows you a plan, with what you didn't say filled in:

> An Ubuntu 26.04 VM on node1, in two slots (`apache-9001` and `apache-9002`): 1 core, 1 GiB of memory, an 8 GiB
> disk, DHCP on vmbr0. The Ubuntu version, size, network and refresh strategy are defaults. Build and launch it?

Say yes, and where it has root on the runner it builds the image, launches the guest, fetches the page and gives you the
address. Without root it stops at the plan and gives you the commands. You can name anything the tree can say in the
same sentence, such as "with 4 cores on node2, VLAN 20". [examples/requests](examples/requests/) has more requests, each
beside the tree it leads to.

In Claude Code, install it from this repository (the plugin is that one folder, its `SKILL.md` at its root, which
Claude Code loads as a single skill, `pvebakery:pvebakery`):

```
/plugin marketplace add sethkor/pvebakery
/plugin install pvebakery@pvebakery
```

To update it, run `/plugin marketplace update pvebakery`, then `claude plugin update pvebakery@pvebakery` in a shell.
It follows `main`, so it may describe a key your release doesn't have yet: your own `pvebakery check` decides. For
another tool that reads Agent Skills, copy the `skills/pvebakery` folder to where that tool looks for them.

## Support

Bugs and component or recipe requests: the [issue forms](https://github.com/sethkor/pvebakery/issues/new/choose).
Questions: [Discussions](https://github.com/sethkor/pvebakery/discussions). Vulnerabilities: privately, see
[SECURITY.md](SECURITY.md). Only the latest release is supported, on a best-effort basis with no SLA.
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).

## Tested with

Proxmox VE 9.3 (9.3.1) on ZFS, with every parent: Debian 13 and AlmaLinux 10 (VM and container) last checked on a
real cluster on 2026-12-17 with pvebakery 0.4.0, Ubuntu 24.04 last with 0.2.0; Ubuntu 26.04, Rocky Linux 10 and
Alpine (VM and container) first built on a real cluster on 2026-12-17, from main after 0.4.2; the Alpine container
needed https://github.com/sethkor/pvebakery/pull/172, now merged (the examples' READMEs give what was measured, and
the fixes those builds needed). The test suite runs every command
against a stand-in for Proxmox VE (`tests/stubpve`) in Debian 12 and 13. If you run it on another setup, an issue
saying whether it worked helps others.

## AI assistance

AI tools have helped write this repository, the code and its tests included. Every change is reviewed and tested
before it's merged.

## Sponsoring

If pvebakery is useful to you, you can [sponsor its development](https://github.com/sponsors/sethkor). It's a
thank-you: sponsorship buys no priority or support.

## Licence

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
