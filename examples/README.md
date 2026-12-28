# Examples

Small, complete trees to copy from. Each directory is a tree of its own (the layout `pvebakery check` expects), so
you can point `tree:` at it to try it, or copy its files into your own tree. On a new install,
`pvebakery init --example NAME` copies one to the site config's `tree`, with this node in its launch templates
(README.md, [Try it](../README.md#try-it)).

| Example | Kind | OS | Refresh strategy | Shows |
|---|---|---|---|---|
| [hello](hello/) | VM (`kind: vm`) | Debian 13<br>Ubuntu 24.04 (off)<br>Ubuntu 26.04 (off)<br>AlmaLinux 10 (off)<br>Rocky Linux 10 (off)<br>Alpine 3.25 (off) | `two-slots`, then `same-identity` | The whole flow: a component, a recipe, a pipeline, a launch template; one component on six parents |
| [hello-ct](hello-ct/) | Container (`kind: lxc`) | Debian 13<br>Ubuntu 24.04 (off)<br>Ubuntu 26.04 (off)<br>AlmaLinux 10 (off)<br>Rocky Linux 10 (off)<br>Alpine 3.24 (off) | `same-identity` | The same for a container, plus a secret written into the guest |
| [github-actions-runner](github-actions-runner/) | VM (`kind: vm`) | Debian 13 | `template` and `same-identity` | A real workload: a resolved dependency, an ephemeral runner, a persistent one |
| [labgate](labgate/) | Container (`kind: lxc`) | Debian 13 | `same-identity` | A real workload in a container: a pinned release checked before it's unpacked, keys supplied at launch and checked by the launch command, a data volume for what the guest writes |
| [labgate-gateway](labgate-gateway/) | Container (`kind: lxc`) | Debian 13 | `same-identity` | The labgate gateway with its device keys from a secret source (files or 1Password): imported by a launch hook at every launch and refresh, checked against the devices first, rotated by `secretRotation: auto` in a `refreshWindow` |
| [adguard-home](adguard-home/) | Container (`kind: lxc`) | Debian 13 | `same-identity` with a data volume | A container kept up by HA: the AdGuard Home DNS server, one copy with `ha` and `replicate` at a static address, a pinned release checked before it's unpacked, a starting configuration written once so its setup wizard never runs, a health check that asks it for a blocked name (not built on a real cluster yet) |
| [claude-remote](claude-remote/) | VM (`kind: vm`) | Debian 13 | `two-slots` with a data volume | A real workload that mustn't be cut off: Claude Code's Remote Control server, a version resolved from an apt channel, refreshed only when its `idleCheck` says idle, its login handed from slot to slot on a data volume, no sshd |
| [home-assistant](home-assistant/) | VM (`kind: vm`) | Debian 13 | `same-identity` with a data volume | A real workload many Proxmox VE users run: Home Assistant's official Docker image ("Home Assistant Container") in a VM, pinned by digest and checked to be the version named, `/config` on a data volume so a refresh loses nothing, how to pass a USB stick through, and how it compares with the Proxmox VE Helper-Scripts |
| [frigate](frigate/) | VM (`kind: vm`) | Debian 13 | `same-identity` with a data volume | A real workload that can use a GPU: the Frigate video recorder's official Docker image in a VM, its build test detecting objects in a sample clip on the CPU, Debian's standard kernel in place of the cloud one, recordings on NFS and the database on a data volume, how to pass an Intel iGPU through (built, launched, refreshed and rolled back on a nested node on the CPU, and refreshed and put back on a physical node with an Intel iGPU; NFS not tried yet) |
| [immich](immich/) | VM (`kind: vm`) | Debian 13 | `same-identity` with a data volume | An application of several containers with a real database: the Immich photo library under Docker Compose, from its release's own Compose file with every image pinned by digest, its database password a secret, the database dumped before a newer release first starts, and how to restore it after a rollback (not built on a real cluster yet) |
| [pihole](pihole/) | Container (`kind: lxc`) | Debian 13 | `same-identity` with a data volume | A service that must stay up, as two copies on two nodes, each refreshed in a `refreshWindow` of its own: Pi-hole installed by its own installer with every part pinned and checked, an application that keeps its state under `/etc` moved to a data volume, its admin password from a secret (not built on a real cluster yet) |
| [pve-nested](pve-nested/) | VM (`kind: vm`) | Debian 13 | `same-identity` | A throwaway nested Proxmox VE test node: Proxmox VE installed on the cloud image with a reboot into its kernel, a fresh node identity per guest, an internal NAT bridge for nested guests, root by your SSH key from a secret; on demand: off between tests, a fresh node at each refresh by name |
| [warm-pool](warm-pool/) | VM (`kind: vm`) | Debian 13 | `two-slots` with a data volume, and `warm-pool` | Untrusted jobs: a small dispatcher that gives each job (a prompt for headless Claude Code) a worker VM of its own and rolls it back to a clean snapshot afterwards, the pool's secrets on the dispatcher only, workers replaced without cutting off a job |

The OS is the recipe's `parent:`, one per recipe. "(off)" means that recipe's pipeline has `enabled: false`, so it isn't
built until you set `enabled: true`. pvebakery's parents are Debian 13, Ubuntu 24.04, Ubuntu 26.04, AlmaLinux 10,
Rocky Linux 10 and Alpine (3.25 for a VM, 3.24 for a container), amd64 only (a cloud image for a VM, the Proxmox VE
template for a container). To build an example on another OS, copy its recipe, change `parent:` and add a pipeline
for it, as `hello-ubuntu`, `hello-ubuntu26`, `hello-almalinux`, `hello-rocky` and `hello-alpine` do; components name
no OS, but an example listed only as Debian 13 hasn't been built on the others, so check its steps there. A step that
installs packages is the usual difference: Debian and Ubuntu have `apt-get`, AlmaLinux and Rocky Linux have `dnf`
(`hello-ct`'s component 1.1.0), Alpine has `apk` (its 1.2.0); and Alpine runs OpenRC, not systemd, so a
service needs an init script there (as `hello`'s component 1.1.0 and `hello-ct`'s 1.2.0 show). A recipe's name
needn't say its OS: the `-ubuntu` (24.04), `-ubuntu26`, `-almalinux`, `-rocky` and `-alpine` suffixes only tell each
example's recipes apart, and `hello` and `hello-ct` are the Debian 13 ones.

[requests](requests/) holds more trees, one for each of a few requests in plain words ("Build me an Ubuntu VM with Apache
installed, serving a hello world page"), as an AI tool with the [skill](../skills/pvebakery/SKILL.md) should write them.
`pvebakery init --example` doesn't take them.

[secret-sources](secret-sources/) isn't a tree: it holds the reference secret-source wrappers, for 1Password and AWS
([docs/secret-sources.md](../docs/secret-sources.md)).

[pvebakery.yaml](pvebakery.yaml) is a full site config with every default ([docs/config.md](../docs/config.md)), plus
`runner.node: node1` (the defaults name no runner) and the `sources` the example trees resolve (whose default is none).

`pvebakery --config examples/pvebakery.yaml --root examples/<name> check` validates each, and CI runs it on every
example; tests/test_examples.py checks the conventions below. The same files, plus the cases the tests need, are the
test tree in the repository's `tests/fixtures/tree/` (not in the release tarball); a test keeps the two identical.

Conventions in every example: documentation addresses (`192.0.2.0/24`, `2001:db8::/32`), the documentation MAC block
(`00:00:5E:00:53:XX`, upper case as `check` requires), node names `node1` and `node2`, VMIDs in the 9000s, bridge `vmbr0` with no VLAN, and host
names under `example.com` and `example.net`.

Each example's README ends with its minimum requirements: instance memory and cores, disks, free space and memory on
the runner node, measured where it says so.
