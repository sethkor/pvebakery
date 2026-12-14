# pvebakery

[![CI](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml/badge.svg)](https://github.com/sethkor/pvebakery/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sethkor/pvebakery/badge)](https://scorecard.dev/viewer/?uri=github.com/sethkor/pvebakery)
[![Release](https://img.shields.io/github/v/release/sethkor/pvebakery)](https://github.com/sethkor/pvebakery/releases/latest)
[![License: Apache-2.0](https://img.shields.io/github/license/sethkor/pvebakery)](LICENSE)

An image pipeline for Proxmox VE, modelled on EC2 Image Builder: declare components, recipes and pipelines in YAML,
and pvebakery builds, tests and distributes VM and container images across your cluster, then refreshes the guests
that run them, keeping their identity. Rebuild, don't patch.

> Status: early. The code (validator, builder, distributor, refresher and scheduler), the installer and the systemd
> units are here, with a test suite on a stand-in Proxmox VE. Next: a try-it walkthrough.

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
| Base image | Parent | A Debian cloud image (VMs) or the Proxmox VE Debian template (containers), downloaded and verified against its published checksums |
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
| `pvebakery check` | anywhere | Validate every document of the tree and its cross-references |
| `pvebakery run --dry-run [PIPELINE ...]` | a node | What each pipeline would build and why; builds nothing |
| `pvebakery storage` | the runner, as root | The datasets and the Proxmox storage on every online node: run it once, first |
| `pvebakery cache` | the runner, as root | Every recipe's newest parent on every online node |
| `pvebakery run PIPELINE` | the runner, as root | Build and test one image now (the daily run starts this as a unit) |
| `pvebakery distribute` | the runner, as root | Every published image on every online node, old builds pruned |
| `pvebakery refresh [GUEST ...]` | the runner, as root | Guests onto their target image; a guest named is refreshed outside its window, and a hold on it released |
| `pvebakery daily` / `summary` | every node (timers) | The daily run and the weekly summary; on any node but the runner they exit quietly |
| `pvebakery sources` | a node | Resolve every dependency source now, as JSON |
| `pvebakery units DIR` | a node | Write the systemd units, named for `naming.unit_prefix` (`install.sh` runs it) |

`pvebakery --help` lists them with their options, and `--version` says the release.

## Try it

A walkthrough is still to come. Until then, [examples/](examples/) has three complete trees: `hello` (a VM, with a
same-identity and a two-slots guest), `hello-ct` (a container) and a GitHub Actions runner image. Each passes
`pvebakery check` with [examples/pvebakery.yaml](examples/pvebakery.yaml), and its README says what it shows.

## Install

On **every node**, as root, from a pinned release: the version and the tarball's sha256 from the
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

`install.sh` installs `python3-yaml` if it's missing, puts the release in `/usr/local/lib/pvebakery/<version>` with
`/usr/local/sbin/pvebakery` pointing at it, writes the systemd units (`pvebakery@<pipeline>.service`,
`pvebakery-refresh.service`, and the daily and weekly-summary timers, named for your `naming.unit_prefix`) and keeps
the previous release as a rollback. Running a newer release's `install.sh` upgrades. It never writes your site
config or tree. Then, once:

1. **The site config**, the same on every node: `/etc/pvebakery/pvebakery.yaml`, root's, mode 0644. Set
   `runner.node` (or `runner.check`) and your storage; [docs/config.md](docs/config.md) has every setting, and
   [examples/pvebakery.yaml](examples/pvebakery.yaml) is a full one.
2. **The tree**, on every node, where the config's `tree` says (default `/etc/pvebakery/tree`): your components,
   recipes, pipelines and launch templates, usually a git checkout. `pvebakery check` validates it.
3. **On the runner:** `pvebakery storage` makes the ZFS datasets and the Proxmox storage on every node, then
   `pvebakery cache` fetches the parent images. `pvebakery run --dry-run` says what would build and why.
4. **Then run `install.sh` again** on every node, to enable the timers now there's something for them to do (with
   `PVEBAKERY_CONFIG` set, if your config is elsewhere, as the units will be).

From then on the daily timer builds what's due and refreshes the guests. `pvebakery --help` lists every command.

**Rolling back** to the release before, on every node: point the links back and rewrite the units from it (the units
run a release's own path, so `current` alone isn't enough), with the site config the install used (a unit's
`Environment=PVEBAKERY_CONFIG` line names it, if it isn't the default), then reload systemd:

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
- [Examples](examples/): hello (VM), hello-ct (container), a GitHub Actions runner image

## Support

Bugs and component or recipe requests: the [issue forms](https://github.com/sethkor/pvebakery/issues/new/choose).
Questions: [Discussions](https://github.com/sethkor/pvebakery/discussions). Vulnerabilities: privately, see
[SECURITY.md](SECURITY.md). Only the latest release is supported, on a best-effort basis with no SLA.
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).

## Tested with

Proxmox VE 9 on ZFS, with the Debian 13 and Ubuntu 24.04 parents the requirements name. The test suite runs every
command against a stand-in for Proxmox VE (`tests/stubpve`) in Debian 12 and 13. If you run it on another setup, an
issue saying whether it worked helps others.

## AI assistance

AI tools have helped write this repository, the code and its tests included. Every change is reviewed and tested
before it's merged.

## Sponsoring

If pvebakery is useful to you, you can [sponsor its development](https://github.com/sponsors/sethkor). It's a
thank-you: sponsorship buys no priority or support.

## Licence

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
