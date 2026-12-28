---
name: pvebakery
description: Write, change or review a pvebakery tree for Proxmox VE - its components, recipes, pipelines, launch templates and launch hooks. Use when the user mentions pvebakery, or when working in a directory that has components/, recipes/, pipelines/ and launch-templates/ of YAML. Covers the tree's layout, the rule that a component or recipe version is never edited, which refresh strategy takes which guest, where secrets go, and checking the tree with pvebakery check before it's pushed.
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
   `pvebakery run --dry-run` builds nothing and says what each pipeline would build and why.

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
