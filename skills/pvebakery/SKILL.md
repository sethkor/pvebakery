---
name: pvebakery
description: Write, change or review a pvebakery tree for Proxmox VE - its components, recipes, pipelines, launch templates and launch hooks. Also builds a VM or container on Proxmox VE from a request in plain words, such as an Ubuntu VM with Apache. Use when the user mentions pvebakery, asks for a guest where pvebakery is in use, or when working in a directory that has components/, recipes/, pipelines/ and launch-templates/ of YAML. Covers the tree's layout, the rule that a component or recipe version is never edited, which refresh strategy takes which guest, where secrets go, and checking the tree with pvebakery check before it's pushed.
---

# pvebakery

pvebakery is an image pipeline for Proxmox VE on EC2 Image Builder's model: a tree of YAML says what to build
(components, recipes, pipelines) and what runs the images (launch templates). Guests are rebuilt and replaced, never
patched in place.

1. **`pvebakery check` wins over this page**, which may be newer or older than the release you have. It changes
   nothing and needs only python3 and PyYAML, so it runs anywhere: `pvebakery --root TREE check`. It names the
   problems it found, not always all of them: fix them and run it again until it passes. A tree is checked against
   its site's config (its secret sources and `resolve:` sources, and paths and names such as `guest.config_dir`), so
   where the site config isn't in its usual place, give it, and `--config` must come first:
   `pvebakery --config FILE --root TREE check`. Not installed? Say so; don't install it unasked.
2. Every key is in [docs/tree.md](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md). Search it for the key
   you need; it's too long to read whole. The [examples](https://github.com/sethkor/pvebakery/tree/main/examples) are
   whole trees that pass `check`: copy from the nearest one.
3. Unknown keys are refused, so never guess one. If the tree can't say what you need, see
   [When the tree can't say it](#when-the-tree-cant-say-it).
4. Every other command runs on a node, most of them as root, and most change the cluster (`pvebakery run PIPELINE`
   builds, `pvebakery refresh` replaces guests, `pvebakery purge` removes images and state): never run one unasked.
   For a guest the user asked you to build, their yes to its plan is the asking ([Build me a guest](#build-me-a-guest)).
   `pvebakery run --dry-run` builds nothing and says what each pipeline would build and why.

## Build me a guest

For "Build me an Ubuntu VM with Apache installed, serving a hello world page", or a change to a guest the tree has:

1. **Read first:** the site config (`/etc/pve/pvebakery/pvebakery.yaml`, or the file the user gives) and its `tree`, for
   the nodes, bridge, VLAN, naming and VMIDs in use. On a node, `pvesh get /cluster/resources --type vm` lists every
   VMID taken; without one, say that yours are only known to be free in the tree. Ask, in one message, only for what
   you can't find and mustn't guess, such as a static address and its gateway.
2. **Turn the request into keys** with the map below. Before you write anything, tell the user about:
   - a conflict, with the choices: `two-slots` can't have a static `address`, and a container can't be `two-slots`;
   - anything no key can say ([When the tree can't say it](#when-the-tree-cant-say-it)). Never drop it silently or set
     it by hand on the guest.
3. **Write the tree,** reusing its infrastructure and distribution files. A change follows the version rule below:
   software means a new version of its component, or a new component, and always a new recipe version; size, network
   and schedule are edits to the launch template or pipeline. Run `pvebakery check` until it passes.
4. **Show a short plan and get one yes** for the build and the launch: kind, parent, node, VMIDs, cores, memory, disk,
   network, refresh strategy, and which values were your defaults. For a running guest with a `refreshWindow`, also say
   when the change goes live: in the window (the default) or now, outside it.
5. **Get the change into the runner's own copy of the tree** the way the site does (often a commit and a push), so the
   image isn't built from edits nobody else has. Then, **on the runner, as root:** `pvebakery run PIPELINE` builds and
   tests the image, which takes minutes, and usually launches or replaces the guest too. `pvebakery refresh GUEST` does
   that if the build didn't (a new guest outside its `refreshWindow`, say). A change to the launch template alone needs
   only the refresh, except a bigger `rootDiskGiB`, which comes with the next image (so `run` too). A data volume that
   exists isn't resized: say so.

   **A refresh by name ignores `refreshWindow`** (not `idleCheck`: a busy guest is left alone, exit 3), and a
   `same-identity` guest is down while it's replaced. So for a running guest that has a window, run it outside the
   window only if the user said yes to that. Otherwise a new image goes in at the next daily run in the window (`check`
   warns if it holds none), unless the guest is pinned, held or busy, and takes the launch template's changes with it.
   Most changes to the launch template alone never go in by themselves: refresh by name inside the window, or give the
   user the command and the hours.
6. **Check it from outside the guest** (here, fetch the page) and report its address. On its node, `qm list` shows which
   of two slots runs, and `qm guest cmd VMID network-get-interfaces` a VM's address
   (`pct exec VMID -- ip -4 addr` a container's).

Can't run commands as root on the runner? Stop after `check`, and give the plan and the exact commands (running them is
the yes), or use the site's own way of deploying its tree. Never look for another way to get root.

**Defaults** for what the user didn't say, unless the tree's other guests do it differently:

- A VM on Debian 13. "Ubuntu" with no version is the newest one in the parents table.
- 1 core, `memoryMiB: 1024` (512 for a container), `rootDiskGiB: 4` in the recipe (8 for an Ubuntu VM,
  whose upgrade at build adds a second kernel; 10 for an AlmaLinux or Rocky Linux VM).
- `address: dhcp`, `maxAgeDays: 30`, and no `ha`, data volume or `refreshWindow`.
- `two-slots` for a VM; `same-identity` for one with a static address or a data volume, and for every container (it's
  down for about a minute at each refresh: say so in the plan).
- `healthCheck.baked` tests the service itself, such as fetching the page. The component installs what that needs
  (`curl`, say). It runs on the launched guest too, so with a data volume it mustn't depend on the user's files.

**From words to keys.** A key that isn't here is in docs/tree.md's tables for [components](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#components),
[recipes](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#recipes), [infrastructure](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#infrastructure), [distribution](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#distribution),
[pipelines](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#pipelines) and [launch templates](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#launch-templates).

| The user says | File | Keys |
|---|---|---|
| Ubuntu 26.04, Rocky, a container | recipe | `parent`, `kind` |
| Apache, PHP, a package, a page | component | `phases`, `parameters` |
| 4 cores, 8 GB of memory | launch template | `cores`, `memoryMiB` (8 GB is 8192) |
| give way to the other guests when the node is busy | launch template | `cpuUnits`, under 100 (Proxmox's default). It's weighed only against guests of the same kind, VMs or containers |
| a 40 GB disk | launch template | `rootDiskGiB`. In the recipe, every build would need 10 GiB plus twice it free |
| on node2, VLAN 20, this bridge | launch template | `node`, `network.vlan`, `network.bridge` |
| a fixed address | launch template | `network.address` (`a.b.c.d/nn`), `network.gateway` |
| a fixed MAC | launch template | `network.mac`, or `network.macs` for `two-slots` |
| call it web | launch template | `guestName` (the VMID is added), or `hostname` for a container |
| keep its data, 100 GB at /srv/data | launch template | `dataVolume.sizeGiB`, `dataVolume.mountPoint`. It starts empty and hides the image's files there: fill it in `launchCommand` |
| back up a container's data too | launch template | `dataVolume.backup`. Left out, a container's data volume isn't in Proxmox VE's backups (a VM's is already). The backup job is still theirs to make |
| no downtime when it's updated | launch template | `refresh` (`two-slots`) |
| only update between 2 and 4 am | launch template | `refreshWindow` (`"02:00-04:00"`, in the site config's `timezone`). A refresh by name ignores it, and builds aren't limited by it |
| not while it's busy | launch template | `idleCheck.command` |
| highly available | launch template | `ha` and `replicate`, both; `haRule` for a rule that exists |
| stay on this image | launch template | `pin` |
| off between uses | launch template | `onDemand` |
| this setting in a file, this command at launch | launch template | `files`, `launchCommand` |
| it needs this password or token | launch template | `secrets`. The user puts the value where the site keeps it: never ask for it |
| a container's SSH host key that stays, or of another type | launch template | `hostKey` for a container. A file name alone is an `ed25519` key; in a list, each entry names its `type`, and a key of a new type needs a new file name. Of the types, only `ed25519` and `ecdsa-p384` work with Debian 13's OpenSSH. Changing a running container's: [rotate it](https://github.com/sethkor/pvebakery/blob/main/docs/tree.md#rotating-a-containers-host-key) |
| fail the check if a secret is missing | recipe | `expectsSecrets` |
| rebuild at least weekly | pipeline | `schedule.maxAgeDays` (at most 30) |
| only rebuild on that schedule | pipeline | `schedule.startCondition` (`expression-match-only`) |
| keep 5 images | pipeline | `lifecycle.keep` |
| build it on node2, with more memory | infrastructure | `preferredNode`, `cores`, `memoryMiB` |

**Examples:** [requests like these](https://github.com/sethkor/pvebakery/blob/main/examples/requests/README.md), each beside its tree:
[the one above](https://github.com/sethkor/pvebakery/tree/main/examples/requests/minimal), [sized and placed](https://github.com/sethkor/pvebakery/tree/main/examples/requests/sized), [a static address](https://github.com/sethkor/pvebakery/tree/main/examples/requests/static-address),
[a data volume and HA](https://github.com/sethkor/pvebakery/tree/main/examples/requests/data-ha), [a change](https://github.com/sethkor/pvebakery/tree/main/examples/requests/change), and one that
[can't be done as asked](https://github.com/sethkor/pvebakery/blob/main/examples/requests/README.md#two-slots-and-a-static-address).

## The tree

| Path | What it is |
|---|---|
| `components/<name>/<x.y.z>.yml` | Steps in AWSTOE's document format. A directory `<x.y.z>/` beside it holds that version's files |
| `recipes/<name>/<x.y.z>.yml` | `kind: vm` or `lxc`, a parent image, component versions in order, the root disk's size |
| `infrastructure/<name>.yml` | Where a build runs: node, cores, memory, a VMID range, the network |
| `distribution/<name>.yml` | How many images each node keeps |
| `pipelines/<name>.yml` | One recipe version, its infrastructure and distribution, and when it's due |
| `launch-templates/<guest>.yml` | A guest made from a recipe's images: VMIDs, node, size, network, secrets, health check, refresh strategy |
| `launch-hooks/<name>.sh` | A script run as root on the node after a same-identity container starts |

A pipeline names `<recipe>/<x.y.z>`; a launch template names the recipe alone and runs its newest image, or the one
its `pin` names.

## Rules that are easy to get wrong

- **A component or recipe version is never edited.** A change is a new file: copy `1.0.0.yml` to `1.0.1.yml` (and the
  component's `1.0.0/` directory to `1.0.1/`), change the copy, then point what uses it at the new version. A new
  component version needs a new recipe version that names it, and the pipeline's `recipe:` then names that.
- A file's `name` is its file name (a component's or recipe's: its directory name), and a recipe's `version` is its
  file name. Names are lower-case letters, digits and `-`. Versions are `x.y.z` with no leading zeros.
- YAML is read strictly: no key twice in a mapping, no anchors or aliases.
- Nothing in the tree may name the `local` storage or `/var/lib/vz`.
- A recipe has at most one pipeline, and a launch template's recipe must have one.
- No two launch templates share a VMID, and none may be inside an infrastructure's `vmidRange`.
- An infrastructure that builds an Ubuntu VM needs `memoryMiB: 2048` or more.

**Components.** pvebakery runs a subset of AWSTOE: phases `build`, `validate` and `test`, and the actions
`ExecuteBash`, `CreateFile`, `CreateFolder`, `SetFilePermissions` and `Reboot`.

- A parameter's `type` is `string` and its values are strings, so quote numbers: `port: "8080"`. `{{ port }}` in a
  step's inputs is filled in; a placeholder with a dot in it (AWSTOE's built-in variables) is refused.
- `ExecuteBash` runs its commands as one script under `set -euo pipefail`.
- In a VM recipe every step must be ASCII, as must each shell command of a VM's launch template.
- `build` and `validate` run in the build instance; `test` runs in a new instance made from the finished image, so it
  tests what the image alone makes true.
- The build ends by emptying `/tmp` and `/var/log`. A component's own files are unpacked under `/tmp` (by default), so
  a step must install the ones the image needs.
- A failed step's last lines of output go to the alert channel: print no secret.
- The build takes out whatever would update a guest by itself (unattended-upgrades, apt's and dnf's timers, snapd).
  Don't add an updater; a fix reaches a guest as a new image. The recipe keys `keepAutoUpdates` and `keepSnapd` are
  the exceptions, and each has a cost that docs/tree.md gives.

**Parents.** A recipe's `parent` must match its `kind`:

| | `kind: vm` | `kind: lxc` |
|---|---|---|
| Debian 13 | `debian-13-genericcloud` | `debian-13-standard` |
| Ubuntu 24.04 | `ubuntu-24.04-server-cloudimg` | `ubuntu-24.04-standard` |
| Ubuntu 26.04 | `ubuntu-26.04-server-cloudimg` | `ubuntu-26.04-standard` |
| AlmaLinux 10 | `almalinux-10-genericcloud` | `almalinux-10-standard` |
| Rocky Linux 10 | `rocky-10-genericcloud` | `rocky-10-standard` |
| Alpine | `alpine-3.25-cloudinit` | `alpine-3.24-standard` |

**Refresh strategies.** A launch template's `refresh` decides which keys it takes:

| `refresh` | Guest | Needs |
|---|---|---|
| `two-slots` | A VM. The new image starts in the free slot, then the old slot stops | Two `vmids` and `address: dhcp`. Never `mac`; `macs` (two) only if the MACs must be fixed |
| `same-identity` | A VM or a container. One VMID and MAC for good; the root disk is swapped in place | One VMID in `vmids` |
| `warm-pool` | VM workers handed out and rolled back by a dispatcher you write | Its own keys: see docs/tree.md |
| `template` | Proxmox template VMs that something else makes linked clones from | Its own keys: see docs/tree.md |

A container (`kind: lxc`) takes `same-identity` only.

**Health checks.** `healthCheck` needs `baked`, `command` or both. `baked` is what the image alone makes true: the
build's test instance runs it too, and a failure fails the build. `command` is what only the launch makes true
(secrets, files, the data volume).

**Secrets.** Never put a secret's value in the tree.

- A launch template's `secrets` lists names: a file in the site's secrets directory, `{from, as}` for one in a
  subdirectory of it, or `{source, ref, as}` to read one from a secret source the site config names. Each arrives in
  the guest as a file under `/etc/pvebakery/secrets/` (the default `guest.config_dir`, plus `secrets/`).
- A launch template's `files` are world-readable (0644): not for secrets.
- A recipe's `expectsSecrets` lists the names its software reads, so `check` refuses a `two-slots` or `same-identity`
  launch template that doesn't supply one.
- A test phase that needs a secret gets it from the pipeline's `testSecrets`, never from the component. Those are
  written only into the test instance, under `/run/pvebakery/secrets/` by default, not where a guest's secrets go.
- A launch hook writes data only. Code belongs in the image, built by a component.

## A small tree

Six files that pass `check`: a Debian 13 VM, rebuilt when Debian has a fix, in two slots.

```yaml
# components/hello/1.0.0.yml
name: hello
description: A page served on a port
schemaVersion: 1.0
parameters:
  - port:
      type: string
      default: "8080"
      description: The TCP port the page is served on
phases:
  - name: build
    steps:
      - name: Unit
        action: CreateFile
        inputs:
          - path: /etc/systemd/system/hello.service
            content: |
              [Service]
              ExecStart=/usr/bin/python3 -m http.server {{ port }} --directory /usr/share/doc
              DynamicUser=yes

              [Install]
              WantedBy=multi-user.target
            permissions: "0644"
            overwrite: true
      - name: Enable
        action: ExecuteBash
        inputs:
          commands:
            - systemctl enable hello.service
  - name: test
    steps:
      - name: Running
        action: ExecuteBash
        inputs:
          commands:
            - systemctl is-active -q hello.service
```

```yaml
# recipes/hello/1.0.0.yml
name: hello
version: 1.0.0
kind: vm
parent: debian-13-genericcloud
components:
  - name: hello
    version: 1.0.0
    parameters:
      port: "8080"
rootDiskGiB: 4
```

```yaml
# infrastructure/default.yml
name: default
node: runner
cores: 2
memoryMiB: 2048
vmidRange: [9900, 9999]
network:
  bridge: vmbr0
  vlan: null
terminateOnFailure: true
```

```yaml
# distribution/every-node.yml
name: every-node
lifecycle:
  keep: 3
```

```yaml
# pipelines/hello.yml
name: hello
recipe: hello/1.0.0
infrastructure: default
distribution: every-node
schedule:
  startCondition: dependency-updates-available
  maxAgeDays: 30
enabled: true
```

```yaml
# launch-templates/hello.yml
name: hello
recipe: hello
refresh: two-slots
vmids: [9001, 9002]
node: node1
cores: 1
memoryMiB: 1024
network:
  bridge: vmbr0
  vlan: null
  address: dhcp
healthCheck:
  baked: systemctl is-active -q hello.service
enabled: true
```

## Before the tree is pushed

1. Run `pvebakery --root TREE check` and fix what it names until it passes. Read its warnings too.
2. Read your diff for an edited version: a `components/` or `recipes/` file that already existed should be unchanged.
3. On a node, `pvebakery run --dry-run` says which pipelines the change makes due.

## When the tree can't say it

Don't work around it: no guest made by hand, no change made on a running guest, no key `check` doesn't know. Tell the
user what's missing and offer to write it up as an [issue](https://github.com/sethkor/pvebakery/issues/new/choose).
