# Installing pvebakery

The README's [Install](../README.md#install) is the quick start: install a release, write the site config, add a
tree, then `storage`, `cache` and `run`. This page has the detail: what `install.sh` does, the other nodes in the
cluster, secret sources, a config kept somewhere else, upgrading, rolling back and uninstalling.

A few Proxmox VE terms this page uses:

- **Node:** one Proxmox VE server. A **cluster** is several nodes joined together; one node on its own works too.
- **The cluster filesystem** is `/etc/pve`. Proxmox VE keeps it the same on every node, so a file written there on
  one node is on all of them at once. Writing to it needs **quorum**: more than half the cluster's nodes (or votes)
  up and talking to each other.
- **The runner** is the one node that builds, caches parents, distributes images and refreshes guests. The site
  config says which node it is ([docs/config.md](config.md#runner)).

## Contents

- [Installing a release](#installing-a-release)
- [Checking a release's provenance](#checking-a-releases-provenance)
- [Checking a release's tag](#checking-a-releases-tag)
- [What install.sh installs](#what-installsh-installs)
- [The other nodes](#the-other-nodes)
- [The site config](#the-site-config)
- [Secret sources](#secret-sources)
- [Upgrading](#upgrading)
- [Rolling back](#rolling-back)
- [Uninstalling](#uninstalling)
  - [Removing the storage and the state](#removing-the-storage-and-the-state)
- [Moving the site config to /etc/pve](#moving-the-site-config-to-etcpve) (from 0.2.0 and earlier)

## Installing a release

Run the README's [install block](../README.md#install) on **one node**, as root. It pins two things from the
[releases page](https://github.com/sethkor/pvebakery/releases): the version, and the tarball's sha256 (in each
release's notes and its `SHA256SUMS`). `sha256sum -c` refuses a tarball that doesn't match, before anything in it
runs.

`install.sh` takes these options:

| Option | What it does |
|---|---|
| (none) | Installs here, then lists the cluster's other nodes and asks before installing on them |
| `--all-nodes` | Installs here and on every node it offers, without asking |
| `--this-node` | Installs here only |
| `--with-op` | Also installs 1Password's `op` CLI, here and on the nodes it installs ([Secret sources](#secret-sources)) |
| `--rollback [X.Y.Z]` | Goes back to an older release instead of installing this one ([Rolling back](#rolling-back)) |
| `--uninstall` | Removes pvebakery's own files instead of installing ([Uninstalling](#uninstalling)) |

`--all-nodes` and `--this-node` can't be used together, and neither can `--rollback` and `--with-op`, or `--uninstall`
and either of them. With no terminal (a script, say) and no `--all-nodes`, it asks nothing and installs here only.

Every installed release carries its own `install.sh`: `/usr/local/lib/pvebakery/current/install.sh --this-node` runs
it again on a node, with no tarball to unpack.

## Checking a release's provenance

This is optional. Do it anywhere with the [GitHub CLI](https://cli.github.com/), with `v` set as in the install block.
Each release has a build provenance attestation of its tarball, attached as `pvebakery-vX.Y.Z.tar.gz.sigstore.json`.
Check it pinned to the release workflow on `main`: without `--signer-workflow` and `--source-ref`, `gh` accepts
provenance that any workflow in the repository made, a branch's too.

```sh
curl -fLO https://github.com/sethkor/pvebakery/releases/download/v$v/pvebakery-v$v.tar.gz.sigstore.json
gh attestation verify pvebakery-v$v.tar.gz --bundle pvebakery-v$v.tar.gz.sigstore.json -R sethkor/pvebakery \
  --signer-workflow sethkor/pvebakery/.github/workflows/release.yml --source-ref refs/heads/main
```

## Checking a release's tag

This is optional too. Each release's tag is signed with the maintainer's SSH key. Check it in a clone, against a copy
of the key that you keep yourself, not one fetched at the same time. The key changed after v0.18.0:

| Releases | Key | Fingerprint | Keep it in |
|---|---|---|---|
| After v0.18.0 | RSA, 4096 bits | `SHA256:Pxa1CPH1BO9867s+PfOF3gPoFmeUNxD8B2t4WEyp0dg` | `signers` |
| Up to v0.18.0 | Ed25519 | `SHA256:N7viM2OrVDj/iAI8ui7z6DzPHUwfKcvlTnWKhxu35D4` | `signers-old` |

**Keep each key in a file of its own.** The old key signs nothing new, so a later release signed with it isn't genuine,
and with both keys in one file `git` would accept it. The line for `signers`:

```text
pvebakery-release namespaces="git" ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQCXqeucGjd9OwinDckbO36/86XQkILBZ1aJ41tlsZeCUs+jUMcPryxAByx9AfJfJPGUauv6HTbt7gmWxdxKpR5B++Sd/2RXv7rsgr0FQKLVOIpnAWAYtDpM0lm1sB3Z9OoOTFrOwchsma4pyTpe1Edp0efrcztMBJHel1FU17rw3SzBa3M/iSxGuQLad6NFroFSnsOZriXhuILmDQ5Tx0y2h+cOfCmBSS95F6vfSg/vAL0awu8NZdWgh1jxjAJDLMSIJBg4NTPiYcrinzedCWClmxCSolTBu9EnPVjni0wM9BoZ735xxvJZ4MwZGo9v9/gqCXQVFFF/HZX1mP88nEfKq42h3ElEuTf6IJxPqbGhp1Rt8EjrG1z7mPNGjN471HoHRCCX5GTMfqn+99FrunaOpTC/tmkO8N061FY3r2a8JiqLKJpiCW9IYyr7pqbZpijZSbmwt4RqTaklAgD4sJsRZMLYl5VDKN5By+il3AAbDc6mxR8g6EIg4k06ZSLpM0mqg1oE514g9hY0rG7afg+129V6Q73Y4sL843ozoicDAqquc43zNwGKpCdDzjYY3DE7dFvGqX7MIj5ulK+C80Oi4XCa/kE2EuyvNw/ctDwzStS5kI3gmdT3F3tNLuyr+OKfzvwnXPD+1BrSwol7G6CDhyglEmpmf0wnmrE4sh1aHQ==
```

The line for `signers-old`:

```text
pvebakery-release namespaces="git" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOggZQMqkROT4/6pMJF7TBOYcWBOSXtjiG502q2LLvY0
```

**A release after v0.18.0**, with `v` set as in the [README's install block](../README.md#install):

```sh
git fetch --tags
git -c gpg.ssh.allowedSignersFile="$PWD/signers" -c gpg.program=false -c gpg.openpgp.program=false \
  -c gpg.x509.program=false verify-tag -v v$v
```

It must say `Good "git" signature for pvebakery-release`. With a key that isn't in your file it says `Good "git"
signature with` and then `No principal matched.`: that tag isn't genuine. (v0.18.0's copy of this page doesn't say
that.) Its `tag` line must also name the version you asked for: an older release's tag under a newer name has a good
signature too. (The three `false` settings make git refuse a PGP or X.509 signature,
which it would otherwise check against your own keyring instead of that file.)

**A release up to v0.18.0:** the same with `signers-old` in place of `signers`, and `git rev-parse refs/tags/v$v` must
print the object ID listed [below](#the-tags-the-old-key-signed). A tag with another ID isn't the one released, even if
its signature verifies.

### Getting the new key

- **You have a copy of the old key:** check v0.18.0's tag with it, as above, then copy the `ssh-rsa` line that
  `git show v0.18.0:docs/install.md` prints into `signers`. v0.18.0 is the last release signed with the old key, and it
  publishes the new one for this. This step rests on the old key alone.
- **You have neither key:** you have to trust one copy to start with. Take the line for `signers` above, and compare its
  fingerprint (`ssh-keygen -lf` on a file holding the line from `ssh-rsa` on) with the one on
  [v0.18.0's release page](https://github.com/sethkor/pvebakery/releases/tag/v0.18.0), which can't be edited. Both come
  from this repository's GitHub account, so that catches a changed page here, not a stolen account. After that, keep
  your copy.

### The tags the old key signed

Whoever can change this repository can change this list too. The next release after v0.18.0 is the first to have it in
a signed tag: check that tag with the new key, take the list from its `docs/install.md`, and keep it with your copy of
the keys.

| Tag | Object ID |
|---|---|
| `v0.1.0` | `3fea6920fc0546f6f7bd6fc8d666287b0a511bb7` |
| `v0.1.1` | `03fd18eef72ba46bda7e92c1395ea3c109f16ff7` |
| `v0.1.2` | `af749323c83f3bcda6661191dea110f18f59864b` |
| `v0.1.3` | `6a1ec4a8cde9ea7044599004093bc3ad90c39d2c` |
| `v0.2.0` | `8c4a1018727d59247fa758b58b5c0f9ecfe6a9b1` |
| `v0.3.0` | `c8b8e855cb373ed6cf305c462b69edb4f7589fe6` |
| `v0.3.1` | `2ce9171726f954d3bb2a905b2c3b72c376793cae` |
| `v0.4.0` | `e3ade9bffaa6d7ed5ea8370795922e0b9d9182f0` |
| `v0.4.1` | `b0a7346422cb22eaa1c080f5260ea98e66efa8b3` |
| `v0.4.2` | `cea319817b1045124fc10e17c2d1e64618a2db67` |
| `v0.5.0` | `341407e540821a555ff6330985c0dd1e463acf28` |
| `v0.6.0` | `3d50fb196317fe177c008d221d530838a70f7f04` |
| `v0.7.0` | `9a6be962ce287f5cf9f8b735a09f68cbc270d41e` |
| `v0.8.0` | `c379ea0fe4be773c5ab73eae23451ea2953fcc6e` |
| `v0.9.0` | `bd763dfdc46b1985405b53c65b779c968fdc2752` |
| `v0.9.1` | `56b89486e07562b5e5682e353c420fc36ea215f3` |
| `v0.10.0` | `3c3c0b724a061795e75378425384336bad631b76` |
| `v0.11.0` | `bbabd11ec5085da56a6ba0a66060918c20263391` |
| `v0.11.1` | `cb3709980abee5b2358ff30814951d8c89e81254` |
| `v0.11.2` | `b13dddba6851c2326532769803e6dec3e31e63ab` |
| `v0.12.0` | `835032aedcaf6103f65c7fe3d20624b8804fb1d5` |
| `v0.13.0` | `78e78eb762d52587a6205f3510ae42faf5732ec0` |
| `v0.14.0` | `305932faeec9b5c6f7c4e42d13fac6df2d9de69f` |
| `v0.15.0` | `64be2447e349db95407bea30c47c97380f9cb545` |
| `v0.16.0` | `5378e68db0e2f1c1cdd59bf57cdac5f3c46f6f7c` |
| `v0.17.0` | `6505312ec0ff9093a5c01e4491856b37ce54c030` |
| `v0.17.1` | `18d10366f124248df68a890b6a2a148b897c47cf` |
| `v0.17.2` | `8d67726ee7dab69367c4cd52d6be49dc33110893` |
| `v0.18.0` | `d632899fff6f5b6547c5667a8627b17517a35bbd` |

## What install.sh installs

On each node it installs, `install.sh`:

1. Checks this is a Proxmox VE node with Python 3.11 or later, and installs Debian's `python3-yaml` if it's missing.
   That's pvebakery's only dependency beyond Proxmox VE itself. It also installs `sqv` if it's missing (Proxmox VE 9
   has it: apt and `pveam` use it); pvebakery checks the Ubuntu, AlmaLinux and Rocky Linux parents' signed checksum
   files with it, and the Alpine cloud image's signature over the image itself.
2. Puts the release in `/usr/local/lib/pvebakery/<version>`, points `/usr/local/lib/pvebakery/current` at it, and
   points `/usr/local/sbin/pvebakery` at `current/bin/pvebakery`.
3. Writes the systemd units into `/etc/systemd/system`: `pvebakery@<pipeline>.service`,
   `pvebakery-refresh.service`, and the daily and weekly-summary timers. They're named for the site config's
   `naming.unit_prefix` (`pvebakery` by default). It enables the timers.
4. Installs the reference [secret-source wrappers](secret-sources.md) into `/usr/local/sbin`: `pvebakery-op`,
   `pvebakery-op-check` and `pvebakery-aws`. It never writes over a file there that it didn't write; it names it and
   leaves it.
5. Keeps the release before as a rollback, and any older one a running job was started from. While a job started
   through `current` or `/usr/local/sbin/pvebakery` runs, it removes no release, since it can't tell which release
   that job runs.

Only one `install.sh` at a time changes a node, a rollback or an uninstall included. A second one started there waits
up to 4 minutes for the first, then gives up with nothing changed on that node. An `install.sh` of 0.16.0 or earlier
doesn't look for the lock, unless this one's `--rollback` runs it: don't start one beside another.

It never writes your site config, your tree or anything in pvebakery's image storage.

Until there's a site config, the timers exit quietly, so nothing builds yet. They do the same on every node that
isn't the runner. So all nodes can have the timers on, and the runner can move from one node to another. A node
with no site config where pvebakery's state shows it was set up is different: the timers' runs fail there
([config.md](config.md)). That's a config that went missing, or an older install's per-node
`/etc/pvebakery/pvebakery.yaml` that only some nodes have: move it to `/etc/pve/pvebakery/pvebakery.yaml`, which every
node sees ([how](#moving-the-site-config-to-etcpve)).

## The other nodes

Every node needs pvebakery: the runner can move, and every node runs the timers. Once it has installed the release
on this node, `install.sh` lists the cluster's other nodes with the release each has. It offers to install this one on
every online node that has none or an older one:

```text
Other nodes in the cluster (this one, node1, has 1.4.0):
  node2  not installed   install
  node3  1.3.2           upgrade
  node4  offline         skipped: run install-nodes again once it's back
Install pvebakery 1.4.0 on node2, node3? [y/N]
```

How it reaches them:

- It goes over the cluster's own root SSH, with the host keys the cluster pins, the same way `distribute` copies
  images.
- It sends the release it just installed, with its sha256, and checks the sha256 again on the node before anything
  there runs.
- It runs that copy's `install.sh --this-node`, one node at a time.
- A node that fails is named at the end and doesn't stop the rest; `install.sh` then exits 1.

A node that was offline gets the release later: run `pvebakery install-nodes NODE` on any node that has it. Until
then, the weekly summary names that node ([release skew](design.md#release-skew)). `pvebakery install-nodes` with no
names lists and asks, as `install.sh` does; `--all-nodes` installs on every node it offers without asking.

## The site config

The site config is one file for the whole cluster, `/etc/pve/pvebakery/pvebakery.yaml`. Write it once, on any node:
because it's in the cluster filesystem, every node reads the same file and no copy can drift. Writing there needs
quorum.

- `pvebakery init`, as root on the node to be the runner, writes it from
  [examples/pvebakery.yaml](../examples/pvebakery.yaml), a full one, with that node as `runner.node`; it never writes
  over a config that's there (README.md, [Commands](../README.md#commands)). By hand, start from the release's copy,
  `/usr/local/lib/pvebakery/current/examples/pvebakery.yaml`, and create the directory first
  (`mkdir -p /etc/pve/pvebakery`).
- Set `runner.node` (or `runner.check`) and your storage. [docs/config.md](config.md#where-it-lives) has every
  setting, and what the cluster filesystem means for it.
- While `/etc/pve` isn't mounted (pve-cluster down), pvebakery stops with an error rather than read another copy.

**When to run install.sh again.** The systemd units carry four settings from the site config: `naming.unit_prefix`,
`timezone`, `jobs.max_minutes` and `jobs.max_builds`. If you set any, run this on every node once the config is written:

```sh
/usr/local/lib/pvebakery/current/install.sh --this-node
```

Otherwise the timers that are already on pick the config up by themselves.

**A config somewhere else.** To keep it at another path, set `PVEBAKERY_CONFIG` to that path. The file must then be
at that path on every node, and the units name it, so run `install.sh --this-node` on every node with
`PVEBAKERY_CONFIG` set:

```sh
PVEBAKERY_CONFIG=/path/to/pvebakery.yaml /usr/local/lib/pvebakery/current/install.sh --this-node
```

## Secret sources

Only if guests take secrets from 1Password or AWS. Each needs three things
([docs/secret-sources.md](secret-sources.md#setting-one-up) has the detail):

1. **The provider's CLI** on every node that can be the runner.
   - 1Password: `install.sh --with-op` installs `op` from 1Password's apt repository, its signing key pinned, here
     and on the nodes it installs. To add it later: `/usr/local/lib/pvebakery/current/install.sh --this-node
     --with-op` on this node, then `pvebakery install-nodes --all-nodes --with-op` for the other nodes.
   - AWS: its CLI is a manual install.
2. **The credential,** once, on any node: `pvebakery secret-source set-credential SOURCE`.
3. **A check** that each node can read it: `pvebakery secret-source check --ref SOURCE=REF`.

## Upgrading

Run a newer release's `install.sh`: the README's [install block](../README.md#install) with the new version and its
sha256. It upgrades in place, and offers the new release to the other nodes as above. The release before stays, for
[rolling back](#rolling-back).

## Rolling back

First read what [Upgrading](config.md#upgrading) says about going back from the release you're on. To go back to the release before, run this on one node, as root:

```sh
/usr/local/lib/pvebakery/current/install.sh --rollback
```

It goes back to the newest release older than the one `current` points at; `--rollback X.Y.Z` names another one. The
release has to be one an install kept in `/usr/local/lib/pvebakery`: the two newest, any older one `current`
pointed at or the units ran, and any a running job was started from.

On this node, it runs the older release's own `install.sh --this-node` from there. That puts back that release's
links, its systemd units and its secret-source wrappers, and reloads systemd. The units run a release's own path, so
pointing `current` back by hand isn't enough.

- **The site config:** the one the units were written from. If a unit names one in an `Environment=PVEBAKERY_CONFIG`
  line (a config kept somewhere else), that one; with `PVEBAKERY_CONFIG` set, that one instead. If the units name more
  than one, it stops and asks you to set `PVEBAKERY_CONFIG`: that happens when units from another
  `naming.unit_prefix` are left in `/etc/systemd/system`, which an install tells you to remove.
- **A running job** carries on with the release it started from. The older release's `install.sh` then prunes as an
  install does; from 0.3.1 on that never removes a release a running job was started from (0.3.0's doesn't look).
- **The release you rolled back from** stays in `/usr/local/lib/pvebakery`. To go forward again, run its `install.sh`.
- **Nothing to go back to** (no older release kept): it says so and changes nothing.

Then it lists the cluster's other nodes, as an install does, and offers the older release to every node on a newer
one, after asking (or on every one with `--all-nodes`; `--this-node` stops here). Each gets that release sent from
this node, so a node that no longer has it gets it too, and runs its own `install.sh --this-node`. A node with no
release or an older one is left alone. A node that was offline: once it's back, run the newer release's
`install.sh --rollback X.Y.Z` again, from its directory, `/usr/local/lib/pvebakery/<newer X.Y.Z>/install.sh` (the
listing names it). `current/install.sh` and `pvebakery` are the older release's now, and before 0.5.0 they have no
`--rollback`. On this node, which runs the older release already, it runs that release's `install.sh` again, which
changes nothing that's in place, then offers it to the others. Run it the same way, with the version, to finish a
rollback that stopped partway: run again without one, it would pick the release before the older one.

It goes back to 0.3.0 or later: earlier releases' `install.sh` has no `--this-node`, so it skips them, and refuses
one named. For those, on every node, point the links back, rewrite the units from the release and reload systemd,
by hand:

```sh
old=X.Y.Z   # the release to go back to, still in /usr/local/lib/pvebakery
ln -sfn "$old" /usr/local/lib/pvebakery/current
/usr/bin/python3 -I /usr/local/lib/pvebakery/$old/bin/pvebakery units /etc/systemd/system   # with PVEBAKERY_CONFIG
systemctl daemon-reload
```

Those releases don't read `/etc/pve/pvebakery/pvebakery.yaml` either: put a copy of the config back in
`/etc/pvebakery` on every node first.

## A unit of your own

pvebakery's own units have what a stop needs. If you run `pvebakery run` or `pvebakery refresh` from another systemd
unit, a transient one (`systemd-run`) included, give it both of these, so a stop can't cut a put-back, a
build's or failed refresh's cleanup, or a new guest's create short:

- `KillMode=mixed`: a stop then signals pvebakery alone, not the ssh and pvesh calls it is making.
- `TimeoutStopSec=`, copied from the installed `<naming.unit_prefix>-refresh.service`: the longest a put-back takes.
  Check it again after an upgrade.

## Uninstalling

To remove pvebakery's own files from every node, run this on one node, as root:

```sh
/usr/local/lib/pvebakery/current/install.sh --uninstall
```

First it lists the cluster's other nodes and, after asking (or on every one with `--all-nodes`; `--this-node` skips
them), runs each one's own `install.sh --uninstall --this-node` there. Then it does the same here. A node whose
release has no `--uninstall` (one installed before it was added) is named and left as it is: remove it there by
hand (below). A node that was offline: once it's back, run
`/usr/local/lib/pvebakery/current/install.sh --uninstall --this-node` on it.

On each node it removes:

- the systemd units pvebakery wrote (the ones that start with its `# Written by` header, whatever
  `naming.unit_prefix` named them), after disabling their timers, then reloads systemd;
- `/usr/local/sbin/pvebakery`, if it's the link `install.sh` made;
- the secret-source wrappers in `/usr/local/sbin`, if they're the copies pvebakery wrote and nobody changed;
- `/usr/local/lib/pvebakery`: every release kept.

It refuses while a pvebakery process runs on the node (a build, a refresh, a command someone typed), before it
changes anything, and looks again once the timers are disabled. A unit, a link or a wrapper it didn't write is left
alone and named. Run again, it removes what's left, and says so when there's nothing.

It keeps, on purpose:

- the site config, `/etc/pve/pvebakery/pvebakery.yaml` (or wherever `PVEBAKERY_CONFIG` put it), and the tree;
- `/etc/pve/priv/pvebakery`: the state, the records, the secrets guests were given and the secret sources'
  credentials (`pvebakery purge --state` removes them: [below](#removing-the-storage-and-the-state));
- the datasets (`rpool/pvebakery` by default), the `pvebakery` Proxmox storage and the images in it (`pvebakery purge
  --storage`);
- every guest, and every disk a guest uses;
- `python3-yaml` and `sqv`, and `op` with 1Password's apt repository if `--with-op` installed them (`apt-get remove
  1password-cli`, then remove `/etc/apt/sources.list.d/1password.list` and the keyrings `--with-op` added, if you no
  longer want them).

Installing a release again picks up where it left off: the site config, the tree and the state are still there.

By hand, on a node whose release has no `--uninstall`, as root (`pvebakery` is the default `naming.unit_prefix`; use
yours), with no pvebakery process running:

```sh
p=pvebakery
systemctl disable --now $p-daily.timer $p-summary.timer
grep -l '^# Written by `pvebakery units`' /etc/systemd/system/$p*.service /etc/systemd/system/$p*.timer | xargs -r rm
systemctl daemon-reload
rm -f /usr/local/sbin/pvebakery /usr/local/sbin/pvebakery-op /usr/local/sbin/pvebakery-op-check \
  /usr/local/sbin/pvebakery-aws   # the wrappers only if you didn't change or write them yourself
rm -rf /usr/local/lib/pvebakery
```

### Removing the storage and the state

`install.sh --uninstall` keeps what pvebakery made beside its software. To remove that too, run `pvebakery purge`
first, on one node, as root, while pvebakery is still installed:

```sh
pvebakery purge --storage --state
```

It works on any node, with or without a tree. `--storage` and `--state` each name one part, and it does the parts in
this order:

1. **`--storage`**: the `pvebakery` Proxmox storage (`pvesh delete /storage/pvebakery`, for the whole cluster), then
   `zfs destroy -r` of the dataset (`rpool/pvebakery` by default) on each online node. The images, the cached parents,
   the manifests and baselines and the build logs go with it (if you install pvebakery again, `pvebakery storage` and
   `run` make them again). A node's dataset is destroyed only when it's mounted where the site config says,
   carries the marker `pvebakery storage` leaves (`lib/.initialized`) and holds no dataset but its `store`, `lib`
   and `log`; any other is named and left. It's refused when a `zfspool` storage's pool (the one behind
   `storage.disk`, say) is the dataset or inside it, so guests' disks never go with it, and when another storage's
   path is inside the dataset's mountpoint (one under an ID `storage.pve_id` had before, say, which the guests using
   it name): once no guest uses that storage, remove it (`pvesh delete /storage/<ID>`, which deletes no file) and run
   `purge` again. An offline or unreachable node is named, with what to run once it's back: `pvebakery purge
   --storage` again, or `zfs destroy -r rpool/pvebakery` on that node.
2. **`--state`**: `/etc/pve/priv/pvebakery`, once for the cluster: the state, the records, the secrets guests were
   given and the secret sources' credentials in its `sources/` (a credential file a source names elsewhere stays).
   What's in that directory goes whole, by its name pvebakery's own. If the site config sets `state.dir`,
   `state.records` or `secrets.dir` elsewhere, that directory may hold others' files too, so only what pvebakery
   writes there goes: the state files, the recipes' records and the secret fingerprint key. **Every file in a
   `secrets.dir` elsewhere stays**, container host keys included: delete them yourself. What stays is named, and such
   a directory is removed only when nothing is left in it. It refuses a path in `/etc/pve` that isn't below
   `/etc/pve/priv/`, and one that holds the site config or the tree or is inside the tree.

Each part first lists what goes, the number of image files on each node included, and asks (`[y/N]`); `--yes` skips
the question. With no terminal (a script, say) and no `--yes`, it removes nothing. `--state` isn't done after a
`--storage` that was refused, answered no or left a dataset; `--state` on its own still removes the state.

It refuses, before removing anything:

- while an image job (a build, a refresh, `distribute`) runs anywhere in the cluster;
- with `--storage`, while any guest's config, on any node, names `pvebakery:` anywhere: a disk, a `cicustom`
  snippet (a guest started from an image keeps one), a snapshot's. It lists their VMIDs: destroy those guests, or
  take the storage out of their config, first. It looks again after the question.

It never touches a guest or its disks (on `storage.disk`, `local-zfs` by default), the site config, the tree or the
software. Until `install.sh --uninstall` removes the timers, the runner's daily run alerts that it didn't run,
since there's no storage or state left.

## Moving the site config to /etc/pve

pvebakery 0.2.0 and earlier read `/etc/pvebakery/pvebakery.yaml`, a copy on every node. It's still read when
`/etc/pve/pvebakery/pvebakery.yaml` isn't there, so an existing install keeps working. To move to the one shared file:

1. Install a later release on every node first. Its units find the config by themselves; 0.2.0's named
   `/etc/pvebakery/pvebakery.yaml`.
2. Then, on one node, copy it in and remove the old one. Use a copy and a remove rather than `mv`: `mv` tries to keep
   the file's owner and mode, and the cluster filesystem sets those itself.

   ```sh
   mkdir -p /etc/pve/pvebakery
   cp /etc/pvebakery/pvebakery.yaml /etc/pve/pvebakery/ && rm /etc/pvebakery/pvebakery.yaml
   pvebakery check
   ```

3. Remove `/etc/pvebakery/pvebakery.yaml` on every other node. While the `/etc/pve` one is there, the others are never
   read, and `pvebakery check` and `install.sh` warn about a copy left behind. A node can't tell whether its copy
   matched the one you moved, so compare them before removing them if you're not sure they were the same.
