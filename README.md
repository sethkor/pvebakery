# pvebakery

[![CI](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml/badge.svg)](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sethkor/pvebakery/badge)](https://scorecard.dev/viewer/?uri=github.com/sethkor/pvebakery)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18146/badge)](https://www.bestpractices.dev/projects/18146)
[![Release](https://img.shields.io/github/v/release/sethkor/pvebakery)](https://github.com/sethkor/pvebakery/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

An image pipeline for Proxmox VE, modelled on EC2 Image Builder: declare components, recipes and pipelines in YAML,
and pvebakery builds, tests and distributes VM and container images across your cluster, then refreshes the guests
that run them, keeping their identity. Rebuild, don't patch.

> Status: released, and young (0.x): each release is a signed tag on the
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
  refreshed from the new image rather than upgraded in place. Nothing in an image updates itself: apt's timers,
  unattended-upgrades and, on Ubuntu, Canonical's news, Pro and firmware-metadata timers are taken out at the build,
  and snapd too unless the recipe keeps it (`keepSnapd`). A recipe can keep what its parent ships instead
  (`keepAutoUpdates: true`, [tree.md](docs/tree.md#recipes)); its guests then drift from their baseline.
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
| Base image | Parent | A Debian 13 or Ubuntu 24.04 cloud image (VMs) or Proxmox VE standard template (containers), downloaded and verified against its published checksums |
| Infrastructure configuration | `infrastructure/<name>.yml` | Where and how a build runs: the build node, cores and memory, a VMID range, the network |
| Distribution configuration | `distribution/<name>.yml` | How many versions to keep. Every image goes to every online node: nodes are the regions |
| Image pipeline | `pipelines/<name>.yml` | A recipe version, its infrastructure and distribution, and when the daily run starts it |
| Image (AMI) | `<prefix>-<recipe>-<x.y.z>-<build>.qcow2` or `.tar.zst`, plus a JSON manifest | The built, tested artefact on every node's image storage |
| Launch template | `launch-templates/<guest>.yml` | Everything about a guest that isn't in the image: VMIDs, node, size, network, secrets, files, health check, HA, replication, refresh window |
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
- **Debian 13 and Ubuntu 24.04 parents, amd64 only.** Images are built from Debian 13 (the cloud image for VMs, the
  Proxmox VE standard template for containers) or Ubuntu 24.04 LTS (the same two: its cloud image and Proxmox VE's
  Ubuntu 24.04 standard template). Each parent names its security index and its CVE scanner: for both Debian parents
  these are Debian's (the `trixie-security` index and `debsecan`); both Ubuntu parents use Ubuntu's (`noble-security`,
  and Canonical's security notices evaluated with OpenSCAP's `oscap`, which needs test instances of at least 2048 MiB: `check` refuses less for a VM and warns for a container).
- **Root SSH between nodes**, as a standard Proxmox VE cluster sets up, with host keys pinned by the cluster's
  `ssh_known_hosts`: images are copied to every node over it.
- **Outbound network:** every node downloads its parents (`cloud.debian.org` and, for an Ubuntu VM recipe,
  `cloud-images.ubuntu.com`, over HTTPS; container templates through Proxmox's own `pveam`); the runner resolves the
  sources (each parent's security index: Debian's on `deb.debian.org`, Ubuntu's on `security.ubuntu.com`, both over
  HTTPS; `api.github.com` and the apt indexes your `sources` name); the build instances reach their distribution's
  mirrors (Debian's, or Ubuntu's `archive.ubuntu.com` and `security.ubuntu.com`) and whatever your components
  download; and the test instances reach their distribution's mirrors, and for the CVE scan Debian's security
  tracker (`debsecan`, a Debian parent) or `security-metadata.canonical.com` over HTTPS (Canonical's OVAL, an Ubuntu
  parent).
- **One runner:** the site config names the node that builds, distributes and refreshes (`runner.node`), or a command
  that says which one it is (`runner.check`). With neither, nothing runs.
- Python 3.11 or later and `python3-yaml` on the nodes: Proxmox VE 9 comes with Python 3.13, and `install.sh`
  installs `python3-yaml` from Debian if it's missing.

## Why it runs as root

pvebakery does root-level work on every node, so it runs as root there. Each need, and what uses it:

| Need | Used by |
|---|---|
| **`pct exec`** into a container: its build steps, its baseline and its CVE scan. The Proxmox API has no way to run a command in a container | `run`, `refresh` |
| **Writing into a container's mapped root filesystem** before its first start: the host key, its secrets and the launch template's `files`, as the container's mapped root. A host-root file operation | `refresh` |
| **Local `pvesh`**: creating, configuring and destroying guests, guest agent calls, storage. On a node `pvesh` runs only as root | `storage`, `cache`, `run`, `distribute`, `refresh` |
| **Root SSH to the other nodes**, the cluster's own, to run `qm`, `pct` and file copies there | `storage`, `cache`, `run` (a build node that isn't the runner), `distribute`, `refresh` |
| **ZFS**: creating its datasets and setting their quota and properties | `storage` |
| **systemd**: writing its own units and timers, and starting them | `units`, the daily run |
| **Writing the site config into `/etc/pve`**, where only root can write, once at setup | `init` |
| **Secrets and state in `/etc/pve/priv`**, where Proxmox keeps the cluster's secrets, readable only by root by design: guests' secrets, holds, back-offs and run records | `run`, `refresh`, the daily run |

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
| `pvebakery init [--example NAME] [--as-shipped] [--ignore-legacy] [--no-storage] [--dry-run]` | the node to be the runner, as root, once after install | Write the site config from [examples/pvebakery.yaml](examples/pvebakery.yaml) with this node as `runner.node`; with `--example`, copy that example's tree to the config's `tree` path with its launch templates' `node: node1` set to this node (`hello` and `hello-ct` without their Ubuntu recipe and pipeline, `hello` without the fixed-address `hello-same`; `--as-shipped` keeps every file); then `check`, `storage` and `cache` (`--no-storage`: `check` only). It never writes over a site config, into a cluster where pvebakery has state already, beside the older `/etc/pvebakery/pvebakery.yaml` (unless `--ignore-legacy`) or into a tree path that isn't empty; the config goes into `/etc/pve`, so the cluster must be quorate. `--dry-run` says what it would write and run |
| `pvebakery check` | anywhere | Validate every document of the tree and its cross-references |
| `pvebakery run --dry-run [PIPELINE ...]` | a node | What each pipeline would build and why; builds nothing |
| `pvebakery storage` | the runner, as root | The datasets and the Proxmox storage on every online node: run it once, first |
| `pvebakery cache` | the runner, as root | Every recipe's newest parent on every online node |
| `pvebakery run PIPELINE` | the runner, as root | Build and test one image now (the daily run starts this as a unit) |
| `pvebakery distribute` | the runner, as root | Every published image on every online node; old builds pruned (never one pinned or still run), the runner's into a recycle bin for `recycleDays` (default 7) |
| `pvebakery refresh [GUEST ...]` | the runner, as root | Guests onto their target image; a guest named is refreshed outside its window, a hold on it released, and a changed or removed secret applied. With no names (the scheduled run), each guest's secrets are also checked as its [`secretRotation`](docs/config.md#secret-rotation) says, and `auto` can swap a guest onto the same image |
| `pvebakery daily` / `summary` | every node (timers) | The daily run and the weekly summary; on any node but the runner they exit quietly. The summary names each node on another pvebakery release than the runner's ([release skew](docs/design.md#release-skew)) |
| `pvebakery sources` | a node | Resolve every dependency source now, as JSON |
| `pvebakery secret-source test SOURCE REF` | each node that can be the runner, as root | Read one ref from a secret source as a refresh would, and say how it went, never the value ([config.md](docs/config.md#secrets)) |
| `pvebakery secret-source set-credential SOURCE [--file NAME]` | any one node, as root | Write a source's credential into `/etc/pve/priv/pvebakery/sources/` (every node at once), from a prompt that doesn't echo or from stdin, never shown ([secret-sources.md](docs/secret-sources.md#setting-one-up)) |
| `pvebakery secret-source check [SOURCE ...] [--ref SOURCE=REF ...]` | any node, as root | On each node that can be the runner, over the cluster's root SSH: each source's provider CLI and its version, whether its credential is readable, and a test ref's read, never a value ([secret-sources.md](docs/secret-sources.md#setting-one-up)) |
| `pvebakery secrets status [GUEST] [--recorded]` | a node that can be the runner, as root (`--recorded`: any node) | Each guest's secrets and whether it has the current value (`current`, `changed`, `removed`, `unknown`), never a value; `--recorded` reads no source ([config.md](docs/config.md#secret-rotation)) |
| `pvebakery units DIR` | a node | Write the systemd units, named for `naming.unit_prefix` (`install.sh` runs it) |
| `pvebakery install-nodes [NODE ...] [--all-nodes] [--with-op]` | a node, as root | This node's release onto the cluster's other online nodes that have none or an older one, over the cluster's root SSH, after asking (`NODE`: only those, without asking; `--all-nodes`: every one, without; `--with-op`: 1Password's `op` on each too); `install.sh` runs it |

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
step 2 writes the site config; after that, the daily run at 02:15 and 03:00 builds `hello` when it's due, as step 4
does by hand.

**2. The site config and the tree.** Copy the example config into the cluster filesystem, where every node reads
it, and the `hello` tree onto this node, and make this node the runner and the guest's node. The tree drops what
this walkthrough doesn't use: the Ubuntu recipe and pipeline, and the `hello-same` guest, which needs a fixed
address on your network.

```sh
mkdir -p /etc/pve/pvebakery /etc/pvebakery
cp /usr/local/lib/pvebakery/current/examples/pvebakery.yaml /etc/pve/pvebakery/
cp -r /usr/local/lib/pvebakery/current/examples/hello /etc/pvebakery/tree
cd /etc/pvebakery/tree
rm -r README.md recipes/hello-ubuntu pipelines/hello-ubuntu.yml launch-templates/hello-same.yml
sed -i "s/node: node1/node: $(hostname -s)/" /etc/pve/pvebakery/pvebakery.yaml launch-templates/hello.yml
pvebakery check
```

`check` validates the tree and prints `ok:` with what it holds, or every problem it finds, one line each, and
exits 1.

**3. Storage and the parent image.** `storage` makes the `rpool/pvebakery` datasets and adds the `pvebakery` storage;
`cache` downloads the Debian 13 cloud image and checks it against Debian's checksums.

```sh
pvebakery storage
pvebakery cache
```

**4. Build and launch.** `run` builds the image in a build instance, tests a fresh instance made from it, and copies
it to every node. A build then refreshes the guests of its recipe, so it launches `hello`: VM 9001, from the new
image. Its page is on port 8080 (`curl http://<its address>:8080/` says `hello from pvebakery`); the VM's summary in
the web UI shows its address.

```sh
pvebakery run hello
```

**5. Change the component and rebuild.** A component or recipe version is never edited once it's built: a change is a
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

**6. Refresh.** The build has refreshed `hello` already. `refresh` does it by hand, for when a guest was skipped or its
launch template changed; here it finds `hello` up to date.

```sh
pvebakery refresh hello
```

From here, [examples/](examples/) has three more trees: `hello-ct` (a container), a GitHub Actions runner image and
labgate's API gateway in a container. Each passes `pvebakery check` with [examples/pvebakery.yaml](examples/pvebakery.yaml),
and its README says what it shows.
The timers are on already: from here the daily run builds `hello` when it's due.

## Install

On **one node**, as root, from a pinned release: the version and the tarball's sha256 from the
[releases page](https://github.com/sethkor/pvebakery/releases) (each release's notes and its `SHA256SUMS`).

```sh
v=X.Y.Z sha=<the release's sha256>
curl -fLO https://github.com/sethkor/pvebakery/releases/download/v$v/pvebakery-v$v.tar.gz
echo "$sha  pvebakery-v$v.tar.gz" | sha256sum -c
tar -xzf pvebakery-v$v.tar.gz && pvebakery-v$v/install.sh
```

**Checking a release's provenance** (optional, anywhere with the [GitHub CLI](https://cli.github.com/)): each release
has a build provenance attestation of its tarball, attached as `pvebakery-vX.Y.Z.tar.gz.sigstore.json`. Check it
pinned to the release workflow on `main`: without `--signer-workflow` and `--source-ref`, `gh` accepts provenance any
workflow in the repository made, a branch's too.

```sh
curl -fLO https://github.com/sethkor/pvebakery/releases/download/v$v/pvebakery-v$v.tar.gz.sigstore.json
gh attestation verify pvebakery-v$v.tar.gz --bundle pvebakery-v$v.tar.gz.sigstore.json -R sethkor/pvebakery \
  --signer-workflow sethkor/pvebakery/.github/workflows/release.yml --source-ref refs/heads/main
```

The release's tag is signed with the maintainer's SSH key too (`git verify-tag` in a clone, against a copy of the
key you keep yourself; CONTRIBUTING.md, "Releasing").

Once it has installed the release on this node, `install.sh` lists the cluster's other nodes with the release each
has, and offers to install this one on every online node that has none or an older one:

```text
Other nodes in the cluster (this one, node1, has 1.4.0):
  node2  not installed   install
  node3  1.3.2           upgrade
  node4  offline         skipped: run install-nodes again once it's back
Install pvebakery 1.4.0 on node2, node3? [y/N]
```

It goes over the cluster's own root SSH, with the host keys the cluster pins, as `distribute` copies images: it
sends the release it just installed with its sha256, checks that again on the node before anything there runs, and
runs that copy's `install.sh --this-node`, one node at a time. A node that fails is named at the end and doesn't stop
the rest. `--all-nodes` installs on every node offered without asking; `--this-node` installs only here, and so does
a run with no terminal and no `--all-nodes`. A node that was offline gets it later from `pvebakery install-nodes NODE`
on any node that has it; until then the weekly summary names it ([release skew](docs/design.md#release-skew)).

On each node, `install.sh` installs `python3-yaml` if it's missing, puts the release in
`/usr/local/lib/pvebakery/<version>` with `/usr/local/sbin/pvebakery` pointing at it, writes the systemd units
(`pvebakery@<pipeline>.service`, `pvebakery-refresh.service`, and the daily and weekly-summary timers, named for your
`naming.unit_prefix`), enables the timers, installs the reference
[secret-source wrappers](docs/secret-sources.md) into `/usr/local/sbin` (never over a file there it didn't write)
and keeps the previous release as a rollback, and any older one a running job was started from (none is removed
while a job started through `/usr/local/sbin/pvebakery` runs, since which release it runs isn't known). Until there's
a site config the timers exit quietly, so nothing builds yet. Running a newer release's `install.sh` upgrades. It
never writes your site config or tree. Then, once:

1. **The site config**, once, on any node: `/etc/pve/pvebakery/pvebakery.yaml`, in the cluster filesystem, so every
   node reads the same file and no copy can drift (`mkdir -p /etc/pve/pvebakery` first; writing it needs quorum).
   Set `runner.node` (or `runner.check`) and your storage; [docs/config.md](docs/config.md#where-it-lives) has every
   setting and what the cluster filesystem means for it, and [examples/pvebakery.yaml](examples/pvebakery.yaml) is
   a full one. The systemd units carry two things from it, `naming.unit_prefix` and `jobs.max_minutes`, and its
   path if you keep it elsewhere (`PVEBAKERY_CONFIG`, a file that must then be at that path on every node). If you
   do either, run `/usr/local/lib/pvebakery/current/install.sh --this-node` on every node once it's written, with
   `PVEBAKERY_CONFIG` set if it's elsewhere; otherwise the timers already on pick it up by themselves. While
   `/etc/pve` isn't mounted (pve-cluster down), pvebakery stops with an error rather than read another copy.
2. **The tree**, on every node, where the config's `tree` says (default `/etc/pvebakery/tree`): your components,
   recipes, pipelines and launch templates, usually a git checkout. `pvebakery check` validates it.
3. **Secret sources**, if guests take secrets from 1Password or AWS: the provider's CLI on every node that can be the
   runner (`install.sh --with-op` installs 1Password's `op` from its apt repository, its signing key pinned, here
   and on the nodes it installs; later, `/usr/local/lib/pvebakery/current/install.sh --this-node --with-op` on this
   node and `pvebakery install-nodes --all-nodes --with-op` for the other nodes; AWS's CLI is a manual install),
   the credential once with `pvebakery secret-source set-credential SOURCE`, and `pvebakery secret-source check
   --ref SOURCE=REF` to see each node can read it ([docs/secret-sources.md](docs/secret-sources.md#setting-one-up)).
4. **On the runner:** `pvebakery storage` makes the ZFS datasets and the Proxmox storage on every node, then
   `pvebakery cache` fetches the parent images. `pvebakery run --dry-run` says what would build and why.

From then on the daily timer builds what's due and refreshes the guests. `pvebakery --help` lists every command.

### Moving the site config to /etc/pve

pvebakery 0.2.0 and earlier read `/etc/pvebakery/pvebakery.yaml`, a copy on every node; it's still read when
`/etc/pve/pvebakery/pvebakery.yaml` isn't there, so an existing install keeps working. To move to the one shared
file, first install a later release on every node (its units find the config by themselves; 0.2.0's named
`/etc/pvebakery/pvebakery.yaml`), then on one node (a copy and a remove rather than `mv`, which tries to keep the
file's owner and mode, and the cluster filesystem sets those itself):

```sh
mkdir -p /etc/pve/pvebakery
cp /etc/pvebakery/pvebakery.yaml /etc/pve/pvebakery/ && rm /etc/pvebakery/pvebakery.yaml
pvebakery check
```

and remove `/etc/pvebakery/pvebakery.yaml` on every other node: while the `/etc/pve` one is there, the others are
never read, and `pvebakery check` and `install.sh` warn about a copy left behind. A node can't tell whether its copy
matched the one you moved, so compare them before removing them if you're not sure they were the same.

**Rolling back** to the release before, on every node: point the links back and rewrite the units from it (the units
run a release's own path, so `current` alone isn't enough), with the site config the install used (a unit's
`Environment=PVEBAKERY_CONFIG` line names it, if it isn't at a default path), then reload systemd. Rolling back to
0.2.0 or earlier means putting a copy back in `/etc/pvebakery` on every node first: they don't read
`/etc/pve/pvebakery/pvebakery.yaml`.

```sh
old=X.Y.Z   # the previous release, still in /usr/local/lib/pvebakery
ln -sfn "$old" /usr/local/lib/pvebakery/current
/usr/bin/python3 -I /usr/local/lib/pvebakery/$old/bin/pvebakery units /etc/systemd/system   # with PVEBAKERY_CONFIG
systemctl daemon-reload
```

## Docs

- [Design](docs/design.md): concepts, the build and refresh lifecycle, state, scheduling
- [Threat model](docs/threat-model.md): what pvebakery trusts, what it protects, and what it doesn't
- [Configuration](docs/config.md): the site config, `pvebakery.yaml`
- [Secret sources](docs/secret-sources.md): the reference wrappers for 1Password and AWS, and setting each up
- [Examples](examples/): hello (VM), hello-ct (container), a GitHub Actions runner image, labgate (container)

## Support

Bugs and component or recipe requests: the [issue forms](https://github.com/sethkor/pvebakery/issues/new/choose).
Questions: [Discussions](https://github.com/sethkor/pvebakery/discussions). Vulnerabilities: privately, see
[SECURITY.md](SECURITY.md). Only the latest release is supported, on a best-effort basis with no SLA.
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).

## Tested with

Proxmox VE 9.3 (9.3.1) on ZFS, with the Debian 13 and Ubuntu 24.04 parents the requirements name; last checked on a
real cluster on 2026-12-16, with pvebakery 0.2.0. The test suite runs every command against a stand-in for Proxmox VE
(`tests/stubpve`) in Debian 12 and 13. If you run it on another setup, an issue saying whether it worked helps others.

## AI assistance

AI tools have helped write this repository, the code and its tests included. Every change is reviewed and tested
before it's merged.

## Sponsoring

If pvebakery is useful to you, you can [sponsor its development](https://github.com/sponsors/sethkor). It's a
thank-you: sponsorship buys no priority or support.

## Licence

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
