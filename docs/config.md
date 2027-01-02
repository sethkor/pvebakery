# Configuration

pvebakery has two kinds of configuration:

- **The tree**: components, recipes, pipelines, infrastructure, distribution, launch templates and launch hooks.
  It says *what* to build and run. See [design.md](design.md#the-tree).
- **The site config**, `pvebakery.yaml`: where things live on *this* cluster, which node does the work, and how it
  tells you. This page is about this file.

One file serves every node: `/etc/pve/pvebakery/pvebakery.yaml`, in the cluster filesystem ([Where it
lives](#where-it-lives)). pvebakery reads `--config FILE` or `--config=FILE` (only as the first argument), else
`$PVEBAKERY_CONFIG` (empty counts as unset), else the first of these that exists:
`/etc/pve/pvebakery/pvebakery.yaml`, then `/etc/pvebakery/pvebakery.yaml` (the per-node copy 0.2.0 and earlier
read, so an existing install keeps working); with none, every setting is its default. A file named by `--config` or
`$PVEBAKERY_CONFIG` must exist: a missing one is an error, not the defaults. It is loaded strictly: one YAML
document, no aliases, no key twice (in a secret source's `env` too), at most 64 KiB, and **an unknown key or a bad
value fails closed**, naming the file (and the line, for a single key's value), so a typo never silently falls back to
a default. A path is absolute and never `/` itself, however it's written (`//`, `/x/..`). Its hooks run as
root: keep it where only root can write. On a new install, `pvebakery init` writes it from
[examples/pvebakery.yaml](../examples/pvebakery.yaml) with the node it runs on as `runner.node`, and never over a
config that's there (README.md, [Commands](../README.md#commands)).

With no site config, the timers' runs (`daily` and `summary`) do nothing and exit 0, as before `pvebakery init`. If the
default `state.dir` holds a `state.json` or `guests.json`, though, pvebakery was set up and the config is lost (or this
node has no copy of a per-node one): they do nothing and exit 1, so the unit shows as failed and the journal says why.
Nothing is posted, since where to post is in the config, and state in a `state.dir` of your own isn't seen, since that's
in the config too.

## Where it lives

`/etc/pve` is the Proxmox cluster filesystem (pmxcfs): a file written there on one node is the same file on every
node, so the copies can't drift. What that means for the site config:

- **Who can read it:** every file there is owned by root, group `www-data`, and only root can write; outside
  `/etc/pve/priv` the `www-data` group (the Proxmox web UI's and API's processes) can read it too, and its mode can't
  be changed. The site config holds no secret: credentials live in files it names (`secrets.dir` and the secret
  sources' credentials under `/etc/pve/priv`, root-only; the Slack webhook files in `notify.slack.dir`), never in
  the file itself. Keep it that way: never put a token in a hook's or a source's command words, or in a source's
  `env` (they'd be readable there, and in every process listing anyway).
- **Who can change it:** root on any node, which is no change: root on one node is already root on the others over
  the cluster's SSH. Its hooks run as root on the runner, so it is as trusted as the code.
- **Who can run pvebakery:** root. A user outside the `www-data` group can't read the file there, so a command
  run as one stops on "can't read it".
- **Quorum:** a node without quorum sees the filesystem read-only. pvebakery only reads the site config, so reading
  it works; writing it fails at once until quorum is back, and so do writes to pvebakery's own records in `/etc/pve`
  (`state.records`, `secrets.dir`): the job that wrote one fails, or the next run tries again.
- **Not mounted:** while pve-cluster isn't running, `/etc/pve` is an empty directory (or, after a crash, a mount
  that can't be read). Every pvebakery command then stops with an error, exit 2, rather than reading the old
  per-node path or every default: the timers' runs fail, and so do `check` and `install.sh`. `--config` or
  `$PVEBAKERY_CONFIG` names the file and skips the search.
- **Size:** the whole cluster filesystem is held in memory and capped at 128 MiB; the site config's own limit,
  64 KiB, is far below what one file there may hold.
- **No symlinks:** pmxcfs has none, so `/etc/pve/pvebakery/pvebakery.yaml` must be the file itself. Write it with
  `cp` or an editor; `mv` or `cp -a` from another filesystem tries to keep the owner and mode and may fail.
- **Both paths present:** `/etc/pve/pvebakery/pvebakery.yaml` wins and `/etc/pvebakery/pvebakery.yaml` is never
  read; `pvebakery check` and `install.sh` warn that it's left behind. Moving an existing install:
  [install.md, "Moving the site config to /etc/pve"](install.md#moving-the-site-config-to-etcpve).
- **Kept elsewhere** (`--config` or `$PVEBAKERY_CONFIG`): the file must be at that path on every node, and the units
  name it, so `install.sh` runs again with `PVEBAKERY_CONFIG` set
  ([install.md, "The site config"](install.md#the-site-config)). The config the search finds isn't named in the
  units: they find it as pvebakery does.

The tree isn't in `/etc/pve`: it's usually a git checkout, with symlinks and more files than belong in the cluster
filesystem, so it stays on each node (`tree`, below).

## Environment

`$PVEBAKERY_CONFIG` is the only environment variable for operators. The others pvebakery reads (`PVEBAKERY_ROOT`,
`PVEBAKERY_BASE`, `PVEBAKERY_NODE`, `PVEBAKERY_MOUNTS` and more) are hooks for its test suite: they override the
config without its checks, and some switch safety checks off. Never set them on a node. The one that would replace
every upstream with a local file, `PVEBAKERY_SOURCES`, does nothing unless `PVEBAKERY_TESTING=1` is set too.

Every setting has a default, but the defaults name no runner: set `runner.node` or `runner.check`
([`runner`](#runner)). A full example with each default is
[examples/pvebakery.yaml](../examples/pvebakery.yaml), and CI checks that it loads and says the loader's defaults (its
`sources`, whose default is none, declare what the example trees resolve).

## `tree`

Path to the tree. Default `/etc/pvebakery/tree`. Normally a git checkout. `pvebakery --root DIR` overrides it for one
command; launch hooks (`launch-hooks/`) come from the same tree as everything else. A path that doesn't exist reads as
an empty tree (`check` says `ok: 0 components, …`), so check the count after changing it.

## `storage`

| Key | Default | Meaning |
|---|---|---|
| `dataset` | `rpool/pvebakery` | A ZFS dataset on every node, `<pool>/<name>` (below the pool, never the pool itself): `store`, `lib` and `log` beneath it. Its pool must be imported on every node; `pvebakery storage` creates the datasets |
| `base` | null | Where the dataset is mounted; null: `/` + `dataset`, ZFS's default. pvebakery doesn't set the mountpoint: `storage` fails unless the dataset and its children are mounted there |
| `quota` | `50G` | ZFS quota on `dataset` (store, lib and log together; the runner's recycle bin counts, since moving an image there frees nothing until it's deleted): a whole number with an optional `K`, `M`, `G` or `T` |
| `pve_id` | `pvebakery` | The Proxmox VE `dir` storage pvebakery adds, cluster-wide, on `<base>/store`: images (`import`), container templates (`vztmpl`) and cloud-init snippets. Every image goes to `<pve_id>:import` (VMs) or `<pve_id>:vztmpl` (containers); the runner's recycle bin is `<base>/store/recycle`, beside them on the same dataset but outside what Proxmox lists ([design](design.md#the-recycle-bin)) |
| `disk` | `local-zfs` | A `zfspool` storage for build instances' and guests' disks: export reads an instance's zvol or subvolume directly, and guests' volumes are ZFS ones. A guest with `replicate: true` is replicated to every other online node, so with any such guest this storage must exist on every node |

## `state`

| Key | Default | Meaning |
|---|---|---|
| `dir` | `/etc/pve/priv/pvebakery/lib` | The cluster's state, in the cluster filesystem (root-only, the same on every node, needs quorum to write): the last build per pipeline, guests, holds, back-offs, the run record |
| `records` | `/etc/pve/priv/pvebakery` | The per-recipe records `distribute` writes |

## `secrets`

| Key | Default | Meaning |
|---|---|---|
| `dir` | `/etc/pve/priv/pvebakery/secrets` | One file per secret, named as a launch template's `secrets` or a pipeline's `testSecrets` names it. Images never hold secrets: they are written into a guest when it is launched or refreshed |
| `sources` | none | Secret sources, by name: what a launch template's `{source, ref, as}` secrets, and a pipeline's `testSecrets` ones, are read from instead of a file in `dir` ([below](#secretssources)) |

### `secrets.sources`

A secret source reads a value from a secrets manager (1Password, AWS Secrets Manager, Vault, …), so the manager holds
the only copy of each credential. A launch template names it with `{source: <name>, ref: <ref>, as: <name in the
guest>}` ([tree.md](tree.md#launch-templates)); pvebakery reads the value once per launch or refresh, before anything
about the guest changes, and writes it into the guest exactly as a `dir` file is written. A pipeline's `testSecrets`
take the same entry ([tree.md](tree.md#pipelines)): read once per build before any instance is made, and written only
into the test instance.

```yaml
secrets:
  dir: /etc/pve/priv/pvebakery/secrets
  sources:
    op:                                   # the name entries use (lower-case letters, digits, -)
      type: command
      argv: [/usr/local/sbin/pvebakery-op, "{ref}"]
      timeout: 30                         # seconds, 1-120; optional, default 30
    aws-prod:                             # per-source settings in argv: one wrapper, many accounts
      type: command
      argv: [/usr/local/sbin/pvebakery-aws, secretsmanager, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}   # optional, non-secret
```

- **`type: command`.** `argv` is a command as `hooks.*` take one (an absolute path first, one-line strings), with two
  fields: `{ref}`, which must appear at least once and only as a whole argument, so a ref is never split or pasted
  into another word; and `{guest}`, the launch template's name (for a pipeline's `testSecrets`, its test instance's,
  `<naming.instance_prefix>-<pipeline>-<build>-test`), for the manager's audit log. Fields are filled in one
  pass, so a ref holding the text `{guest}` stays as it is.
- **`env`** adds non-secret variables to the fixed environment: config paths (`AWS_CONFIG_FILE`, `VAULT_ADDR`), a
  proxy. pvebakery.yaml isn't in `/etc/pve/priv` and often lives in git, so it refuses: a name in the fixed
  environment (`PATH`, `HOME`, `LANG`) or the loader's (`LD_*`); a name that looks like a credential (it contains
  `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `KEY` or `CREDENTIAL`) unless its value is an absolute path
  (`SOPS_AGE_KEY_FILE`); and a URL with a user or password in it. This is a guard against mistakes, not a boundary:
  the config is trusted as code.
- **A source's own credential lives outside `dir`,** by convention in `/etc/pve/priv/pvebakery/sources/`, root-only.
  Any file in `dir` can be pushed into a guest by a template, so the config is refused if `dir` (or where it
  resolves to) appears in a word of a source's `argv`, `env` or `path`: as the word (a relative one taken from `/`,
  the runner's working directory), in an option joined to its value (`-f/path`, `--x=/path`), or as where the word
  resolves to through a symlink when the config is read. Like the `env` checks, it's a guard against mistakes, not a
  boundary: a wrapper can still read anything root can.
- **Reference wrappers** for 1Password, AWS Secrets Manager and Parameter Store are in
  [examples/secret-sources/](../examples/secret-sources/), with each provider's setup in
  [secret-sources.md](secret-sources.md).
- **The same on every node** that can be the runner, like the rest of `pvebakery.yaml`. A source runs as root, as
  trusted as the config itself.

**The command contract.**

| | |
|---|---|
| Runs | As root on the node running pvebakery (the runner), with its fields filled in. No shell. In a new session: when it ends, its **whole process group** is killed, so a wrapper's child never outlives it. A child that still has the output open is waited for only while it writes: after 2 s of silence what came is the value, so a wrapper waits for its own children |
| Environment | `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, `HOME=/root`, `LANG=C.UTF-8`, plus the source's `env`; nothing inherited. stdin is `/dev/null`, the working directory `/` |
| Success | Exit 0 with the value on stdout, taken **verbatim**: nothing is trimmed, so leave out a trailing newline the guest's software doesn't want. Non-empty, strictly UTF-8 and at most 60 KiB |
| Current value | The value as the provider holds it now, never a local copy or an agent's cache: otherwise a rotation is missed silently |
| Temporary failure | Exit 75 (`EX_TEMPFAIL`), or no answer within `timeout`: the manager is unreachable or rate-limited |
| Permanent failure | Any other exit, empty output, more than 60 KiB, or output that isn't UTF-8: the ref is wrong, revoked or not readable |
| stderr | Its last 3 lines go to the journal (or the terminal, for a build or refresh run by hand), prefixed `secret source <name>: `, never to a notification or a build's `run.log`. The journal can be read by the `adm` and `systemd-journal` groups, so never print the value there |
| Its own credential | The command reads it itself, from a file under `/etc/pve/priv/pvebakery/sources/` |

Each ref is read once per run (once per guest, for a source whose `argv` has `{guest}`). After a source's first
temporary failure in a run, its other refs fail at once without being run, so a host that's down costs one timeout,
not one per ref. A failure changes nothing and is retried each run; it's never a ❌ or a hold. A temporary failure
posts one ⚠️ a day per source, naming the guests it blocked (and, after `warn.source_down_days`, since when); a
permanent one posts one ⚠️ a day per guest. Each run that used a source logs `secret source <name>: <n> refs, <n>
failed, <s> s` and adds `{"event": "secret-source", "source", "refs", "failed", "temporary", "seconds", "at"}` to
`metrics.jsonl`.

In a build, for `testSecrets`, the same failures change nothing either: the build stops before any instance is made. A
temporary one backs the pipeline off for 6 hours rather than retrying each run, and the source's ⚠️ names it (`pipeline
<name> not built, retried after 6 h`); a permanent one is recorded, so the build isn't started again with the same refs,
and posts one ⚠️ for the pipeline (at most one a day). Neither is a ❌. A fix made in the manager alone needs `pvebakery
run <name>` ([tree.md](tree.md#pipelines)).

**`type: file`, for testing.** `path` is a YAML file of `ref: value`, so a test cluster can run the production tree
unchanged by mapping the production source's name to a file:

```yaml
secrets:
  sources:
    op:
      type: file
      path: /etc/pve/priv/pvebakery/sources/test-secrets.yaml   # "op://vault/item/password": not-a-real-password
```

It's read on every resolve (an edit is a rotation), loaded as `pvebakery.yaml` is (one document, no aliases, no key
twice, at most 1 MiB), and refused if group or others have any access to it (keep it 0600); each value is held to a command's rules. Every
failure is permanent, and a parse error names the file and line only, never the line's text. It brings back the
second copy of every credential that sources exist to remove, so it warns wherever it's used, with no switch to
silence it: `check` prints a `warning:` line per file source the tree uses, the journal says
`<template>: secret <name> from file source <source> (testing only)`, and the refresh's ✅ ends
`secrets from file source <source>: testing only` (a build's, `test secrets from file source <source>: testing
only`).

**Checking a source: `pvebakery secret-source test <source> <ref> [--guest <template>]`.** (To check every node
that can be the runner at once, with each one's provider CLI and credential file, `pvebakery secret-source check`;
to write a credential, `set-credential`: [secret-sources.md](secret-sources.md#setting-one-up).) Run it as root on
each node that can be the runner, after installing or changing a wrapper (or the provider's CLI). It reads the ref once,
as a refresh would (the same checks, environment, runner and timeout; no memo, nothing recorded), and reports
everything but the value:

```
secret source op, ref op://vault/item/password: ok in 0.8 s of its 30 s timeout: a value of 24 bytes, UTF-8, not shown
warning: the value ends in a newline, which the guest gets too (it's taken verbatim): have the command leave it out unless the guest's software wants it
```

or, on a failure, `temporary` or `permanent failure after <s> s of its <n> s timeout: <reason>` (a file source has
no timeout part), with the same sanitised reason a refresh logs. The command's stderr goes to the journal (syslog), as a refresh's does, never to the
terminal. `--guest` fills `{guest}` for a source whose `argv` has it (any name: it isn't checked against the tree), and is
ignored by one without it. A stop or a closed ssh session still kills the command's whole process group. It exits 0 when the value would be taken, 75 for
a temporary failure, 1 for a permanent one, and 2, said on stderr, for a source that isn't in `secrets.sources` or
a missing `--guest`.

### Secret rotation

**Fingerprints and `pvebakery refresh <name>`.** On each successful launch or refresh, the guest's row in
`guests.json` records a keyed fingerprint of each secret it was given (file and source entries alike) and the key's
id. A fingerprint is HMAC-SHA256 of `<template>\0<name>\0<value>`, so `guests.json` can be pasted into a bug report
without letting anyone guess a weak secret offline; the key is 32 random bytes in
`<state.records>/sources/.fingerprint-key` (`/etc/pve/priv/pvebakery/sources/.fingerprint-key` by default), made 0600
on first use. A backup of the whole cluster filesystem holds the key too. Without quorum the key can't be made nor the
record written: the refresh still succeeds, and the next one records it. A key file shorter than 32 bytes and over a
minute old (a run killed while making it) is made again; a longer one is left alone, and the journal says to delete
it (the next refresh then makes a new key, and every guest's fingerprints are baselined again).

`pvebakery refresh <name>` of a guest already on its target image reads its secrets again (once it knows the guest is
ours and running) and swaps it onto the same image if any has changed, been added, or been removed from the template
(a removed secret's file would otherwise stay in the guest): rebuild, don't patch. A guest with no record yet, or one
made with another key (lost or replaced), counts as changed and swaps once. The journal says `<guest>: secrets
api-key unchanged, db-password changed` (sorted by name), and the ✅ says `secret db-password changed: applied`; the
refresh's `metrics.jsonl` line gets `"secrets": [names]`. Never a value, a fingerprint or the key. A secret that can't
be read then, or a fingerprint key that can't be read or made, is a journal line and no secret drift: the refresh goes
on with the template drift (whose swap reads the secrets again, and fails as any refresh does; a container's change of
[size alone](tree.md#a-containers-size) fails at once instead) or the up-to-date pass.
If the guest's config can't be read again just before a same-identity swap, the secrets are still applied, and the ✅
says `template drift not checked nor applied`.

**The scheduled run and `secretRotation`.** The scheduled run (`pvebakery refresh` with no names) also checks each
up-to-date guest's secrets, after the rest of its up-to-date pass (HA and replication, its note, `files`, a runner's
registration), so a secret that can't be read never skips that work. What it does is the launch template's
`secretRotation` ([tree.md](tree.md#launch-templates)):

| `secretRotation` | The scheduled run | Default for |
|---|---|---|
| `auto` | Checks at most once a day. If a secret changed, swaps the guest onto the same image inside its `refreshWindow`, as `refresh <name>` would, and posts the ✅ with `secret db-password changed: rotated (secretRotation auto)` | `two-slots` without a `dataVolume` (cattle: a new slot, no downtime; a bad value fails the new slot and the old one keeps running) |
| `notify` | Checks at most once a day and never swaps. If a secret changed, one ⚠️ a day: ``guest app: secret db-password changed in op, not applied: `<hints.refresh>` applies it (a swap onto the same image)`` | `same-identity` (pets: a swap stops the guest, and a bad value means two outages), and `two-slots` with a `dataVolume` (its handover stops the guest for a minute or two while the volume moves over) |
| `manual` | Never checks, and calls no source. Only `refresh <name>`, or a new image, applies a rotation | — |

- **Once a day.** Each guest's row records when its secrets were last read for the check (`secrets_checked`); the
  check is skipped if that was under 20 hours ago. A check that can't read a secret records nothing, so the next run
  tries again (a ⚠️ once a day for the guest, or once a day per source for one that's down).
- **Never in a build's refreshes.** A build refreshes its own recipe's guests onto the new image, nothing more.
- **A row with no record, or one made with another key** (an upgrade, or a lost key) gets a baseline: its
  fingerprints are recorded with no swap and no warning, and the run posts one notice naming every guest it
  baselined: `fingerprints recorded for app, web: refresh them by name to be sure they match`. A baseline can't prove
  the guest has those values.
- **A rotation that fails isn't retried with the same values.** If the new slot or root fails its checks, the ❌ says
  `(a secret rotation)` and `Not tried again with these values`, never `Held`, and the guest's `holds.json` entry
  records `rotation: <digest of the fingerprints tried>`. The check then skips the guest while the values are the
  same, with one ⚠️ a day. Changed values, a new image, or `refresh <name>` try again. A failure before the swap (a
  node offline, a runner on a job) is tried at the next day's check.
- **What a rotation costs.** A two-slots rotation destroys the idle slot, the rollback to the previous image: after
  it, the rollback is the same image with the old values. With `readBack` it runs the handover and
  `hooks.after_readback`, as any refresh does; with a `dataVolume` it hands the volume over, so the guest is down for
  the two slots' shutdowns, a few seconds' move, and the new slot's boot and health check, as at a refresh, which is
  why such a template defaults to `notify`. A same-identity rotation drops the older root disks it had kept. Any
  template drift the guest has is applied with it, as a refresh by name would.

Make the old and new values overlap: between rotating in the manager and the guest's swap, the guest holds the old
value, for up to a day with `auto`, and until you refresh it with `notify` or `manual`. Revoke the old one only once
`pvebakery secrets status` shows every guest on the new one. A two-slots guest's
stopped rollback slot, and a same-identity guest's parked root, keep the old values until the next refresh deletes
them; a rollback to either brings the old value back.

**`pvebakery secrets status [<guest>] [--recorded]`** (root) prints, for each launch template with secrets
(disabled ones too) or whose guest records some, each
secret's source and ref and whether the guest has the current value: `current`, `changed`, `removed` (recorded, no
longer in the template: the guest still has its file) or `unknown` with the reason (`no guest`, `no record`,
`another key`, `no key`, `unreadable key`, `not recorded`, or `not read`, whose reason goes to the journal). It reads
each secret as a refresh would, so run it on a node that can be the runner, where the sources' commands and
credentials are: anywhere else every source's row is likely `unknown (not read)`. `--recorded` reads no source and
only says what's recorded, so it runs on any node. It never makes the key, nor prints a value
or a fingerprint. It exits 0, 1 when `guests.json` can't be read, and 2 for a name that isn't a launch template or
when not run as root.

```
guest  secret       source       ref                      state
app    db-password  op           op://vault/db/password   changed
app    tls-key      secrets.dir  app-tls.key              current
```

## `naming`

| Key | Default | Meaning |
|---|---|---|
| `image_prefix` | `img` | Image file names: `<image_prefix>-<recipe>-<x.y.z>-<build>.qcow2` or `.tar.zst` |
| `note_prefix` | `pvebakery` | A guest's notes say `<note_prefix>-image: <image>` (and `<note_prefix>-rollback: …` for a container's parked root filesystem) |
| `tags.build` | `pvebakery-build` | Tag on build and test instances. pvebakery destroys only guests with this tag, or guests a launch template names |
| `tags.guest` | `pvebakery-guest` | Tag on guests made from launch templates (with `lt-<launch template>`) |
| `tags.template` | `pvebakery-template` | Tag on per-node templates (refresh strategy `template`) |
| `snippet` | `pvebakery-user.yml` | The file name of the build instances' cloud-init user data in the storage's `snippets/`. pvebakery writes it before each VM build: the QEMU guest agent, and sshd's password login off (`ssh_pwauth: false`, which stays in every VM image). Nothing for you to install; a file of that name you wrote before is replaced, and the build log says so |
| `component_dir` | `/tmp/pvebakery-components` | Inside a build instance: where a component's own files are unpacked before each of its phases. Under `/tmp/` or `/var/tmp/`, which the seal empties before export, so they don't stay in the image |
| `user_agent` | `pvebakery` | The HTTP `User-Agent` of every request pvebakery makes itself (dependency sources, the parent images' indexes and checksums, the security indexes), Slack's webhook posts aside |

Changing `image_prefix`, `note_prefix` or a tag on a cluster that already has images or guests makes pvebakery treat
them as foreign: set those once. `snippet`, `component_dir` and `user_agent` are safe to change.

### Fixed names

These are `naming` keys too: the names pvebakery writes into images, guests and the node. Each is one word that goes
into shell commands, unit and file names as it is, so each is checked: no spaces, quotes, `$`, `;` or `/`. A site that
had its own names before it moved to pvebakery sets them here, so its images and guests see no change.

| Key | Default | Meaning |
|---|---|---|
| `temp_suffix` | `.pvebakery-new` | A file written into a guest (a template's `files`, a container's secrets and host keys) goes to `<path><temp_suffix>` first, then is renamed over `<path>`. A `.` and then letters, digits, `_`, `-` |
| `host_key_dropin` | `pvebakery-host-key.conf` | The sshd drop-in in a container's `/etc/ssh/sshd_config.d` naming its host keys (and in the baseline's skips). Ends `-host-key.conf`, so it can't take the name of a drop-in a package or the image ships (pvebakery overwrites it in each container and the baseline doesn't look at it) |
| `seal_dropin` | `zz-pvebakery-seal.conf` | The runtime journald drop-in a build container's seal writes (`/run/systemd/journald.conf.d`). Starts `zz-` and ends `.conf`: journald reads drop-ins from `/etc`, `/run` and `/usr/lib` together in file name order, and the last to set a key wins, so the seal must sort after the image's own (usually `<NN>-<name>.conf`). An image drop-in that sorts after it anyway (`zzz-…`), or one in `/etc/systemd/journald.conf.d` with the same name, still overrides it: don't ship one |
| `data_label` | `pvebakery-data` | A VM's data volume's ext4 label, and its line in the guest's `/etc/fstab`. At most 16 characters (ext4's limit) |
| `created_marker` | `.pvebakery-created` | The file at a data volume's root that holds when it was made |
| `baseline_header` | `pvebakery` | An integrity baseline's first line: `# <baseline_header> baseline v3` (`v4` for one with `# skip-shm:` rules) |
| `unit_prefix` | `pvebakery` | The systemd units: `<unit_prefix>@<pipeline>.service` (runs `pvebakery run <pipeline>`) and `<unit_prefix>-refresh.service` (runs `pvebakery refresh`), which the daily run starts and `install.sh` writes (`pvebakery units`), and the transient `<unit_prefix>-handover-<pid>-<n>` and `<unit_prefix>-reapply-<pid>-<n>` a refresh starts for `hooks.after_readback`, the file a build instance's large output (its baseline) goes through, `/run/<unit_prefix>-out-<random>`, and the `ssl-cert.service` drop-in a container image gets where the snakeoil pair is removed (one keeping ssl-cert with its own `ssl-cert.service` enabled, as Ubuntu's), `/etc/systemd/system/ssl-cert.service.d/<unit_prefix>-early.conf`; a build that purges ssl-cert removes the one a parent image holds, and one under an older prefix if it's unchanged ([design](design.md#build)). Lower case, digits and `-` |
| `instance_prefix` | `bake` | Build and test instances: `<instance_prefix>-<pipeline>-<n>-build` and `-test`. Lower case, digits and `-`. Change it while no build runs: an instance a cut-off build left under the old prefix is never cleaned up, and a ⚠️ once a day names it for you to destroy by hand |
| `log_prefix` | `pvebakery` | Most of pvebakery's errors and warnings start `<log_prefix>: `, and so do the summary lines a caller can grep (a parent cached or an image distributed, and on which nodes; a pipeline due or started; distribution put off). A config error comes before the config is read, so it says `pvebakery:`; a few lines keep their own word (`slack:`, `notify:`, `storage: <node>:`). HA and replication entries' comments say `<guest> (<log_prefix> refresh)`, and a [warm pool](design.md#launch-templates-and-guests) worker's `clean` snapshot `<log_prefix>: <image>, …`. Comments pvebakery wrote before a change keep the old word |

Set these once too. A change doesn't make anything foreign, but what was written under the old name stays as it was: for
example the systemd units: after changing `unit_prefix`, run `install.sh` again (`/usr/local/lib/pvebakery/current/install.sh --this-node`), which disables the old timers, and remove the old units it lists. A
container refreshed onto an image built before a `host_key_dropin` change gets the drop-in under the new name while that
image's baseline skips only the old one, so an audit of running containers reports it as drift until the images are
rebuilt. `data_label` needs care: a VM's data volume keeps the label it was made with, so after a change every same-
identity refresh of a VM with a data volume fails closed (the volume isn't mounted, and the refresh says which label it
has) until the label and the name agree again; so does every two-slots refresh of one, at the new slot's check with
the volume, which puts the volume back. Either set the name back, or relabel each volume (`e2label <device> <new
label>` in the guest) and, at the same time, change `LABEL=<old>` to `LABEL=<new>` in that guest's `/etc/fstab`: with
only the relabel, a reboot before the next refresh leaves the volume unmounted (its fstab line is `nofail`) and the
guest's services writing into the empty mount point on the root disk. No data is lost either way: a volume that has a
filesystem is never reformatted. `created_marker` likewise: after a change, each data volume gets a new marker dated
that refresh beside the old one, so the refresh's `data volume … (created …)` line no longer shows that the volume came
along; rename the old marker in each volume to keep its date.

## `guest`

Paths inside guests. Each is absolute, at least two levels deep (a baseline skip of `<dir>/*` must never be all of
`/etc`), each part letters, digits, `_`, `.` and `-`, not starting with `.`.

`config_dir` is one directory directly in `/etc` (`/etc/<name>`), and a guest's secrets always go in its `secrets`
subdirectory (`<config_dir>/secrets`: not a setting of its own), so neither can be a hook directory nested in a
package's own. The integrity baseline skips both (one level each), so `<name>` may not be a directory in `/etc` the
baseline must never skip, where root's code, logins, schedules, trust and package sources live: `acpi`, `alternatives`,
`apk`, `apparmor`, `apparmor.d`, `apt`, `audit`, `bash_completion.d`, `binfmt.d`, `ca-certificates`, `cloud`, `conf.d`,
`console-setup`, `containers`, `credstore`, `credstore.encrypted`, `cron.*`, `crontabs`, `dbus-1`, `default`,
`depmod.d`, `dhcp`, `docker`, `dpkg`, `environment.d`, `grub.d`, `gss`, `init.d`, `initramfs`, `initramfs-tools`,
`iptables`, `kernel`, `ld.so.conf.d`, `letsencrypt`, `libvirt`, `local.d`, `logrotate.d`, `modprobe.d`,
`modules-load.d`, `needrestart`, `netplan`, `network`, `networkd-dispatcher`, `NetworkManager`, `nftables.d`, `pam.d`,
`periodic`, `perl`, `pkcs11`, `polkit-1`, `ppp`, `profile.d`, `python*`, `qemu`, `rc*.d`, `resolvconf`, `rsyslog.d`,
`runit`, `runlevels`, `security`, `selinux`, `skel`, `ssh`, `ssl`,
`sudoers.d`, `supervisor`, `sv`, `sysctl.d`, `systemd`, `sysusers.d`, `tmpfiles.d`, `udev`, `ufw`, `update-motd.d`,
`X11`, `zsh` and `xdg`. A file planted in one of those is what the audit is there to see. The list is a best-effort
guard, not a proof: any directory whose files root runs or trusts (a package's own config directory, say) would be just
as blind. Use a directory of your own that nothing in the image uses, such as `/etc/<name>`. Each build also checks, in
the build instance once its packages are installed, that no package owns `config_dir`, its `secrets` or anything under
it (`dpkg -S`), and fails naming the directory and the package if one does, or if it can't tell (no `dpkg`). What that
can't see, a directory no package owns that root's own hooks read, is the site's to avoid
([threat-model.md](threat-model.md#residual-risks)). `test_secrets_dir` may not be under a directory users in the guest
can write to (`/run/lock`, `/run/screen`, `/run/shm`, `/run/user`): root writes secrets there. Set these once too, and
change what names them with them: a component's parameter or a launch template's health check that spells the old path
(as the hello-ct example's do) has to follow `config_dir` or `test_secrets_dir`. `test_secrets_dir` must be under
`/run/` (a tmpfs, gone with the instance).

| Key | Default | Meaning |
|---|---|---|
| `config_dir` | `/etc/pvebakery` | Where a guest's config files go by convention (a launch template's `files` may name any path), and its `secrets` subdirectory, where pvebakery writes a guest's secrets (the directory 0700, each file 0600, root's; a template's `files` may not write under it). Every build makes `config_dir` in the image, 0755 and root's, whatever a component left there (a symlink fails the build), so a template's `files` there (0644) can be read by a service that isn't root; a launch from an older image without it makes it 0755 too. The integrity baseline skips `<config_dir>/*` and `<config_dir>/secrets/*`, one level each, as a launch writes there, but records the `<config_dir>` entry itself, so an audit sees a `chmod` or `chown` of it (an image built by an older pvebakery skips that entry too, as its baseline's own skip list says) |
| `test_secrets_dir` | `/run/pvebakery/secrets` | Where a test instance gets its pipeline's `testSecrets`. Must be under `/run/` |

## `timezone`

Default null: the node's own zone. An IANA zone name the launch templates' `refreshWindow` (and the day the daily
warnings are counted in) is read in, and the zone the daily and weekly timers run in (02:15 and 03:00 every day, 09:00
on Mondays), so a window and the runs that look at it go by the same clock. The timers carry it in their units: after
changing it, run `install.sh` again on every node ([install.md](install.md#the-site-config)). Timestamps in state
and manifests are always UTC.

In a zone with daylight saving, 02:15 may not come, or may come twice, on the day the clocks change. The 03:00 run covers
the first, and in the second the later run finds nothing left to build.

## `refresh`

| Key | Default | Meaning |
|---|---|---|
| `replicate_schedule` | `*/15` | The Proxmox replication schedule for guests with `replicate: true`, used when pvebakery creates a replication job: existing jobs keep theirs |

## `warn`

| Key | Default | Meaning |
|---|---|---|
| `source_down_days` | `2` | A dependency source unreachable this many days is a warning (a parent whose signed checksum file doesn't verify warns on its first failure, as "unverified") |
| `image_max_days` | `35` | An enabled pipeline whose newest image is older than this is a warning |

## `jobs`

| Key | Default | Meaning |
|---|---|---|
| `max_builds` | `1` | How many images may build at the same time, 1-8, each of a different recipe ([which jobs run side by side](design.md#which-jobs-run-side-by-side)). At any setting, a build keeps disk space, memory and a VMID for itself while it runs, and `distribute` and `restore-image` leave that space free. Above 1, a build also waits up to 30 minutes when there's too little room beside another; the build unit's start limit is those 30 minutes longer. Before setting it: have this release on every node; give each `vmidRange` that builds share at least one VMID per build, plus any instance kept with `terminateOnFailure: false`; and have room for every instance's disk in `storage.disk`, which pvebakery doesn't check. A build whose `preferredNode` has too little room beside another build goes to the runner instead of waiting, and the runner's memory is only checked when another build keeps some there: have enough on both. After any change, with the same file on every node, rewrite the units as for `max_minutes` |
| `max_minutes` | `240` | The longest a build or a refresh is meant to run, in whole minutes (60-1440), though not an exact cap on its run time: the unit's limit counts from the unit's start, which includes up to 30 minutes' wait for its lock and, for a build, 90 more (30 to wait for the image library, 60 to copy its image and refresh its guests), so a job that never waits may run that much longer. It sets both limits that bound a job, so they move together: the build and refresh units' `TimeoutStartSec` is this plus those (by default 360 minutes for a build, 270 for a refresh), counted from the unit's start, and another node that can't ask whether a job still runs treats the job as finished only once a build's limit and the units' stop limit (the time systemd lets a refresh's put-back finish after stopping it) have passed since the job started. A job on a node that the cluster has down for 30 seconds, and that doesn't answer over SSH, holds nothing up. The limit holds only for jobs the units run: a `pvebakery run` or `refresh` started by hand from a shell has none, and counts for as long as its node can say it runs. Raise it for a refresh that can run longer, such as a `warm-pool` whose workers each wait long for their drain. After any change, with the same file on every node, rewrite the units on each and reload systemd: run `install.sh` again (`/usr/local/lib/pvebakery/current/install.sh --this-node`), or `pvebakery units /etc/systemd/system` (with `PVEBAKERY_CONFIG`, if the config isn't at the default path) then `systemctl daemon-reload`. Until then systemd keeps the limit the units were loaded with, and a unit left longer than the key allows (after lowering it) could outlast its run record |

## `runner`

Only one node builds, caches parents, distributes and refreshes: the runner. Set **exactly one** of `node` and
`check`. With neither, no node is the runner: those commands refuse with "no runner configured", and the daily run and
weekly summary alert, so a cluster never has two runners by accident.

| Key | Default | Meaning |
|---|---|---|
| `node` | null | The runner's node name, as Proxmox VE names it (the short host name) |
| `check` | null | An argv list (absolute path first), run on each node: exit 0 means "this node", 1 "not this node", anything else (or a crash or a 30 s timeout) "can't tell", which counts as not this node and alerts from the daily run. So is a check program missing from the node: a typo in its path alerts rather than leaving the cluster without a runner. For a runner that moves (a lease, an HA resource) |
| `no_line` | null | With `check`: a regular expression with two groups (this node, the holder). Exit 1 is then a plain "no" only with one stderr line that matches it in full and whose two names differ; any other exit 1 is "can't tell". Null: any exit 1 is a plain no |

A cluster-wide run record in `state.dir` also keeps jobs that would clash from overlapping, whichever node they start
on ([which jobs run side by side](design.md#which-jobs-run-side-by-side)).

## `notify`

| Key | Default | Meaning |
|---|---|---|
| `backend` | `none` | `none` (the journal only), `slack` or `command` |
| `slack.dir` | `/etc/pvebakery` | The directory holding the webhook files. They hold secrets: keep each 0600, root's |
| `slack.webhook_file` | `slack-webhook` | File (in `slack.dir`) holding the incoming-webhook URL for routine events |
| `slack.alerts_webhook_file` | `slack-webhook-alerts` | File for alerts, tried first for an alert (falls back to `webhook_file`); null: alerts go to `webhook_file` |
| `command` | null | With `backend: command` (and required by it): an argv list run per event with JSON `{"level": "info" or "alert", "text": …}` on stdin, which must exit 0 within 20 s. The text has `<` and `>` removed, and so is an `@` followed by a letter, digit or `_` (so no `@name` mentions); any other `@` stays |

Whatever the backend, pvebakery prints each event on stderr too, prefixed `<log_prefix>: `, so the journal (or the
terminal, for a run by hand) always has it. A notification that can't be sent never fails a build or a refresh.

## `hooks`

Optional commands (argv lists, absolute path first) pvebakery runs at fixed points. Each is null (not run) by default.

| Key | When | Contract |
|---|---|---|
| `after_readback` | After a refresh reads a key back from a guest (a launch template's `readBack`), so whatever consumes that key picks it up | Run as root in a unit of its own, with no fields (it isn't told which key). Exit 75: busy, retried every 30 s for up to 30 minutes, then given up with an alert (`pvebakery notify --alert`, naming `hints.redeploy`). Exit 76: this node is no longer the runner, and the new runner runs the hook once when it takes over. Any other exit but 0: an alert naming its exit status. The unit's command line is passed to `systemd-run` with `--expand-environment=no`, so a `${...}` in this hook or in `hints.redeploy` is kept as written |
| `export_journal` | Before a refresh deletes a guest's old disk, on that disk's node, to copy its journal out | `{vol}` (the Proxmox volume id), `{guest}` (the launch template's name), `{image}` (the image the disk came from, without `.qcow2` or `.tar.zst`; `unknown-<vol>` if not known). Up to about 27 minutes; a failure alerts and the refresh goes ahead |
| `prune_journals` | When `distribute` applies the lifecycle (keeping the newest images), on each node, to prune those copies | No fields; up to 60 s |
| `archive` | When the lifecycle is about to delete one of the recipe images it prunes, once per image and run, on the runner (on the node pruning it if the runner holds no copy), so an archive keeps it ([design](design.md#the-archive)). Several waiting images of one recipe are archived oldest first, by when they were built | `{image}` (its file name), `{path}` (the file on that node: its storage, or the runner's recycle bin), `{kind}` (`vm` or `lxc`), `{manifest}` (its manifest, JSON, in `<storage.base>/lib`) and `{baseline}` (its integrity baseline beside it, kept on the runner until the archive has taken the image, and copied from there first when the hook runs on another node, checked against the manifest). It runs under coreutils' `timeout` on that node, which signals its whole process group when the distribute's time is up, so a backup client it starts in the foreground is stopped too; it must not leave a process of its own running past its exit (one that leaves the group, such as a daemon, isn't stopped, and the next run's retry could start a second archive beside it). Exit 0: archived, and the image is deleted on every node (into the runner's recycle bin, as before). Anything else, or no time left in the distribute's 15 minutes: the image is kept on every node, the log says why, a ⚠️ alert says so at most once a day, and the next distribute tries again; the recipe's newer images wait for it, so the order holds. It may be given an image it has archived already (a node that was offline, a restored image pruned again): exit 0 then, without storing it again, or a store that goes by when a snapshot was made takes that old image for the newest. An image with no manifest on the runner, or whose baseline the runner lacks (or couldn't copy to the node), isn't archived, so is kept. Newer ones wait after a failed copy, but not for an image with no manifest or a lost baseline |
| `restore` | `pvebakery restore-image <image>`, on the runner, to fetch an archived image back | `{dest}` and `{baseline}` are required: where to write the image and its baseline (`.part` files, renamed into place once checked); also `{image}`, `{kind}` and `{manifest}`, as for `archive`. Up to an hour. Exit 0 and both files written: the image's sha512 and the baseline's sha256 must match its manifest, else neither is kept |

## `hints`

The commands messages tell an operator to run, so they match how your site runs pvebakery. `{name}` is a launch
template, `{vmid}` a guest's VMID. Each is one line whose only fields are those shown, written exactly so: a
conversion or a format (`{name!r}`, `{name:>10}`) is refused. A literal brace is written twice.

| Key | Default |
|---|---|
| `refresh` | `pvebakery refresh {name}` |
| `refresh_force` | `pvebakery refresh --force {name}`: a refresh that doesn't ask the guest's `idleCheck` |
| `redeploy` | `run hooks.after_readback again` |
| `ha_stop` | `ha-manager set vm:{vmid} --state stopped` |

## `sources`

The dependency sources recipes resolve: a recipe parameter `{resolve: <name>}` is the source's current version, and
`{resolve: <name>, field: <field>}` another of its fields. A new version makes a pipeline that resolves it due, and
the image's manifest records what it resolved. The default is none: every source is the site's, by name: lower-case
letters, digits and `-`, not starting with a built-in distro prefix (`debian-`, `ubuntu-`, `almalinux-`, `rocky-`,
`alpine-`) and not ending in `-security`. Those names are kept for the built-in parent images and security indexes (one
per parent's distribution release), today's (`debian-security`, `ubuntu-security`, `ubuntu-resolute-security`,
`almalinux-security`, `rocky-security`, `alpine-3.25-security`, `alpine-3.24-security`) and later ones, so a new built-in never takes a name a site already uses. The parent images are
built in ([Not configurable](#not-configurable-yet)).

| `type` | Keys | Fields | Resolves |
|---|---|---|---|
| `github-release` | `repo` (`owner/name`), `asset` (a file name; `{version}` is filled in), `notes_sha` (optional) | `version`, `sha256` | The repository's latest release (from `api.github.com`): its tag `v<x.y.z>` (or `<x.y.z>`) without the `v`, and the sha256 GitHub records for the asset. With `notes_sha: <marker>`, the release notes' own `<!-- BEGIN SHA <marker> -->` line, if there is one, must agree |
| `apt` | `index` (an `https://` URL of a `Packages` index), `package` | `version` | The newest version of `package` in the index, in dpkg's order (`2.0~rc1` is older than `2.0`; an epoch counts first) |

Each value is checked (a name, a URL, an asset with no field but `{version}`), and a resolved version must look like a
Debian version, or a release's tag like `[v]<x.y.z>`: either goes into the build's steps. pvebakery resolves; the
component downloads, so checking the download is the component's job: one that downloads a `github-release` asset
must also take `{resolve: <name>, field: sha256}` and check the file against it (pvebakery doesn't require it; the
runner example does it), and an `apt` package is checked by apt with the repository's key.

```yaml
sources:
  github-runner:
    type: github-release
    repo: actions/runner
    asset: actions-runner-linux-x64-{version}.tar.gz
    notes_sha: linux-x64
  claude-code-stable:
    type: apt
    index: https://downloads.claude.ai/claude-code/apt/stable/dists/stable/main/binary-amd64/Packages
    package: claude-code
```

## Upgrading

pvebakery is pre-1.0: a release can refuse a site config or a tree that the previous one accepted. It fails closed,
in `check` (which the commands that build or refresh run first), naming what to change, so nothing builds until you
change it. One run of `check` names every key a release no longer accepts, in every document it can read. Each release's
entry below says what to change; read it before you deploy that release.

- **v0.19.1**: nothing to change in the site config or the tree. No guest changes and no build is due because of this
  release. What's new hasn't run on a real node: the tests use a stand-in for Proxmox VE.
  - **Fixed: a container's data volume could not be included in Proxmox VE's backups** from its launch template, so a
    backup job succeeded but saved only the root filesystem. Set
    [`dataVolume.backup: true`](tree.md#backups-of-a-data-volume) on each container whose volume holds something that
    can't be made again: without it, a new container's volume is still left out. The backup job is still yours to make.
  - **Setting it on a container you already have** takes a swap, which stops the container for about a minute: at a
    refresh asked for by name, or at the next image's.
  - **If you've set `backup=1` on a data volume by hand**, it stays, unless the template says `backup: false`.
  - **Before going back to v0.19.0**, take `dataVolume.backup` out of every launch template: `check` there refuses it.
    Containers keep the setting they have. To leave a volume out of backups again, apply `backup: false` first.
- **v0.20.0**: nothing to change in the site config or the tree. No guest changes and no build is due because of this
  release. What's new hasn't run on a real node: the tests use a stand-in for Proxmox VE.
  - **New: [`dataVolume.backup`](tree.md#backups-of-a-data-volume), for containers.** `true` includes the container's
    data volume in Proxmox VE's backups; until now it was always made with `backup=0`. The backup job is still yours to
    make. On an existing container it goes in with a swap, so the container stops for about a minute.
  - **If you've set `backup=1` on a container's data volume by hand**, it stays. Once its template has
    `dataVolume.backup`, the template's wins.
  - **Before going back to v0.19.0**, take `dataVolume.backup` out of every launch template: `check` there refuses it.
    Containers keep the setting they have. To put a volume back out of backups, apply `backup: false` first.
- **v0.19.0**: nothing to change in the site config or the tree. No guest changes and no build is due because of this
  release. What's new hasn't run on a real node: the tests use a stand-in for Proxmox VE.
  - **New: [`cpuUnits`](tree.md#cpu-weight), a launch template's CPU weight** (Proxmox's `cpuunits`), an integer from 1
    to 10000, for VMs and containers. It's a share when the node is busy, not a cap, and it counts only against guests
    of the same kind: VMs against VMs, containers against containers. A container's is set while it runs, a VM's goes
    in with a swap. Left out, nothing is set and nothing is reported.
  - **If you've set a guest's `cpuunits` by hand**, it stays as long as it did before. Once its template has
    `cpuUnits`, the template's wins.
  - **If you audit running AlmaLinux or Rocky Linux VMs with a copy of `integrity.wal_index_empty`**, copy that block
    again, unchanged. A copy made from v0.9.1 to v0.18.1 reports rpm's `rpmdb.sqlite-shm` after a read-write open of its
    database that changed nothing (`rpm --initdb`, say): a false alarm. The new one passes it ([design](design.md)). No
    image or baseline changes.
  - **Before going back to v0.18.1**, take `cpuUnits` out of every launch template: `check` there refuses it. Guests
    keep the weight they have. To put Proxmox's default back, apply `cpuUnits: 100` first.
- **v0.18.1**: nothing to change in the site config or the tree. pvebakery's own code is the same as v0.18.0's: only
  the docs, the tests and the release key changed.
  - **If you check release tags, this is the first release signed with the RSA-4096 key.** Check it with a signers file
    that holds only that key ([install.md](install.md#checking-a-releases-tag)). v0.18.0's copy of that page says to
    keep both keys in one file: don't, as git would then accept a later release signed with the old key too.
- **v0.18.0**: nothing to change in the site config or the tree. Every guest keeps the SSH host key it has, and no
  build is due because of this release. None of what's new here has run on a real guest or node, and no OpenSSH 10.7
  was run: the tests use stand-ins for Proxmox VE and the guests, real `ssh-keygen` keys of the `ed25519` and
  `ecdsa-p384` types only, and made-up keys of the right shape for the two ML-DSA types.
  - **If you check release tags, put the new release key in a signers file of its own** once you've checked this
    release's tag: every later release is signed with it, not with the key that signs this one. With both keys in one
    file, git would accept a later release signed with the old key ([install.md](install.md#checking-a-releases-tag)).
  - **A launch template can name its SSH keys' type:** `ed25519` (the default, as before), `ecdsa-p384`, and the
    post-quantum hybrids `mldsa44-ed25519` (OpenSSH 10.6 or later) and `mldsa87-p384` (10.7 or later). `hostKey` takes
    a list of one or two `{name, type}`, `readBack` and `authorizedKey` a `type`, and a warm pool a `hostKeyType`
    ([the types](tree.md#ssh-key-types)). A `files` entry's `knownHost` key may be any of the four.
    To change a container's host key with no changed-key warning, offer both for a while
    ([how](tree.md#rotating-a-containers-host-key)).
  - **A container's first launch reads its host key before it makes the container.** One that's damaged, or that doesn't
    match its `.pub`, used to leave a stopped container that nothing launched again until it was destroyed. Now no
    container is made, and each run tries again.
  - **The `claude-remote` example's component installs `openssh-client` by name**, and its README says how to clone from
    GitHub over SSH with RSA keys. If your tree has a copy, there's nothing you have to change.
  - **Before going back to v0.17.2**, undo any use of the new types. It takes Ed25519 only:
    - `check` there refuses a `hostKey` list, a `type` and a `hostKeyType`: put `hostKey` back to the file name of an
      Ed25519 key and take the other two out. The guest has to have an Ed25519 key at each `readBack` and
      `authorizedKey` path again.
    - `check` there doesn't read a `knownHost` entry's key file, so one of another type fails the launch or refresh.
    - A container gets its Ed25519 host key back at its next swap. A client that has only the new key then gets the
      changed-key warning.
- **v0.17.2**: nothing to change in the site config or the tree, unless your tree has a copy of an Ubuntu VM example
  (below). pvebakery itself is the same as v0.17.1: the changes are in the examples, the agent skill and the docs.
  - **If your tree has a copy of `hello-ubuntu` or `hello-ubuntu26` with a 4 GiB root disk,** its build can run out of
    space when Ubuntu has a newer kernel than its cloud image. The examples' recipes are now 1.0.1, with
    `rootDiskGiB: 8`. Do the same in yours, as a new recipe version, and name it in your pipeline.
- **v0.17.1**: nothing to change in the site config or the tree.
  - **A recipe removed from the tree, with all its images and manifests, no longer counts as manifests behind.** Its
    pipeline's entry in `state.json` gave a ⚠️ a day and kept every recipe's old baselines on every node. `distribute`
    now removes those baselines again; the entry can stay. If only the pipeline's file is gone and the recipe's is
    still in the tree, it still counts ([design](design.md#a-runner-whose-manifests-are-behind)).
- **v0.17.0**: nothing to change in the site config or the tree, unless they hold a value that `check` now refuses (the
  first item), a `refreshWindow` was chosen for timers in another zone than `timezone`, or an `apt` source's `index`
  redirects to http (both below). The upgrade's `install.sh` rewrites the units.
  - **`check` refuses values that only failed later, or did the wrong thing:**
    - in the site config, a path that comes to `/` however it's written (`//`, `/x/..`), a `file` secret source's too;
      a variable set twice in a secret source's `env`; and a hint with a conversion or a format in a field (`{name!r}`,
      `{name:>10}`), even one that worked;
    - in the tree, a `network.bridge` with a character other than letters, digits and `_ . -`; a `files` path that is
      `<guest.config_dir>/secrets` itself; a launch template whose guest's name, `<guestName or name>-<vmid>`, would
      pass 63 characters (shorten its `name`, or set `guestName`); `schemaVersion: true`; and a directory of a
      component's files that can't be listed, which used to be left out of the image.
  - **A secret source's stderr no longer goes to `run.log`.** A build with `testSecrets` from a `command` source used
    to copy the last 3 lines of the command's stderr there. Logs already written keep them: if a source of yours ever
    printed a value on stderr, delete those `run.log`s (`<storage.base>/log/<pipeline>/*/run.log`, on each node that
    has run builds) and rotate the value. A build run by hand now shows the lines on the terminal only.
  - **A secret source's command must wait for its own children.** Once it has exited, a child that still holds its
    output open is waited for only until it has written nothing for 2 seconds; what came by then is the value. It used
    to be waited for until the timeout. The wrappers pvebakery ships do wait ([the contract](#secretssources)).
  - **The timers run in the site config's [`timezone`](#timezone), if it's set.** They used the node's own zone, so
    with another one set, the daily run and the weekly summary move. A `refreshWindow` was always read in `timezone`,
    so one chosen to match the old times may now hold no run, and its guest is then skipped: run `pvebakery check`
    after upgrading, which warns about each, and move the window to hold 02:15 or 03:00. After changing `timezone`, run
    `install.sh` again on every node.
  - **`daily` and `summary` exit 1, not 0, when the site config is gone** but the default `state.dir` holds pvebakery's
    state, so the units show as failed. That includes a node without its copy of a per-node
    `/etc/pvebakery/pvebakery.yaml`: [move it to `/etc/pve`](install.md#moving-the-site-config-to-etcpve).
  - **A refresh no longer destroys a guest that has a volume its config doesn't name.** Proxmox would delete that
    volume with it. The ❌ names the volume and nothing changes: copy or free it by hand, and the next refresh goes on.
    A new guest that fails beside such a volume is stopped and kept, not removed: destroy it by hand too if the ❌ says
    so ([tree.md](tree.md#a-two-slots-data-volume)).
  - **A new VM left half-made is recorded in `guests.json`** (its creation failed, and it was kept or couldn't be
    removed), and no refresh takes it as the guest until it's destroyed: the ❌ says how. One that an earlier release
    left there isn't recorded: destroy it by hand. Before going back to v0.16.0, destroy any the ❌ calls half-made:
    it would swap a same-identity one as if it were the guest ([tree.md](tree.md#a-two-slots-data-volume)).
  - **A same-identity VM's swap deletes only the old root disks pvebakery recorded.** It used to delete every detached
    disk, a data volume detached by hand too. Now each ✅ names the ones it leaves, until you attach or delete them.
    Before going back to v0.16.0, attach the ones you want to keep: its next swap deletes every detached one
    ([tree.md](tree.md#a-same-identity-vms-detached-disks)).
  - **A systemd stop waits for a new VM's or container's create to end**, or for the import of a same-identity VM's new
    root disk, at worst 17 minutes. A unit of your own needs `KillMode=mixed` for that too
    ([install.md](install.md#a-unit-of-your-own)). Either is now stopped whole on the guest's node when it passes 15
    minutes, the same limit as before. A swap stopped there may leave a half-made disk: `pvesm free` it by hand if its
    ❌ names one.
  - **A two-slots guest with neither slot running** keeps the slot last made active as the rollback, and takes it out
    of HA and replication once the new slot is active. That slot could be destroyed, or start again beside the new one.
    With a `dataVolume`, a stopped slot that looks like a failed new one is refused, and the ❌ says how to settle it.
  - **A runner that missed another node's builds no longer prunes newer images or refreshes guests down to an older
    one.** Until it has the manifests, or has built the recipe itself, guests of that recipe get no new image unless
    pinned, and a ⚠️ a day says how to copy the manifests ([design](design.md#a-runner-whose-manifests-are-behind)).
  - **New ⚠️s, each at most once a day:** a guest's root disk smaller than its launch template's `rootDiskGiB` (the
    next image's refresh makes it that size); a container's changed size left unset because its secret rotation failed;
    and a pinned image whose copies in storage and in the recycle bin differ.
  - **Options set by hand on a container's `rootfs` line** (`mountoptions`, `acl`, `quota`) now stay through a refresh,
    where each one cleared them. Remove any you don't want.
  - **A build cut off by the runner shutting down isn't recorded as failed:** the next daily run builds it if it's
    still due. A time limit or `systemctl stop` is recorded as before.
  - **Upstreams are checked more strictly.** A redirect from https to http is refused: give an `apt` source an `index`
    that stays on https. An `apt` source's newest version now goes by dpkg's order, so it may resolve to another
    version (with `~`, an epoch, or 1.2-2 beside 1.2.1-1, say) and start a build. A signature an upstream refuses (401
    or 403, say) is "unverified", with a ⚠️ the same day, as a missing one already was.
  - **`pvebakery purge` removes less.** `--storage` refuses while another Proxmox storage's path is inside the dataset.
    `--state` removes only the files pvebakery writes from a `state.dir`, `state.records` or `secrets.dir` set outside
    `/etc/pve/priv/pvebakery`. The secrets there stay, container host keys too, and it names what's left: delete them
    yourself. It still exits 0 ([install.md](install.md#removing-the-storage-and-the-state)).
  - **Only one `install.sh` at a time changes a node.** A second waits up to 4 minutes, then exits 1 with nothing
    changed there. One of v0.16.0 or older doesn't look for the lock: don't start it beside another.
  - **The handover unit's name has a number more,** for anything that matches it: it is now
    `<unit_prefix>-handover-<pid>-<n>`.
- **v0.16.0**: nothing to change in the site config or the tree, unless a container's size was changed by hand and should
  stay (the first item).
  - **The scheduled run now sets a container's cores, memory and swap to its launch template's**, while it runs and
    inside its `refreshWindow`, when nothing else differs. It used to only report the difference. **A size changed by
    hand (`pct set --memory` in an emergency, say) is put back to the template's at the next window, and so is one that
    already differs when you upgrade:** put a size you want to keep in the launch template first. A resize that fails its
    checks is put back and not tried again until the launch template or the image changes, or `pvebakery refresh <name>`
    applies it. VMs, and any other difference, are still only reported ([tree.md](tree.md#a-containers-size)).
  - **New: [`jobs.max_builds`](#jobs), builds of different recipes at the same time.** The default is 1, one at a time
    as before. Set it only once every node has this release: an older one doesn't know the key and refuses the config.
    A config made from this release's `examples/pvebakery.yaml`, as `pvebakery init` does, has it.
  - **Before going back to v0.15.0 or older, wait for every running build to end** (`pvebakery run --dry-run` shows
    them), then remove `jobs.max_builds` from the config on every node if it's there, even at 1. v0.15.0's clean-up goes
    by the build tag, not by who made an instance, so it can destroy the instance and staging of a build that's still
    running. It normally waits for that build to end, on any node, but not when the build's own node is offline or cut
    off from the cluster.
  - **Build instances say which build made them,** in a `pvebakery-owner:` line of their notes, and staging has a
    directory per build. The clean-up of a cut-off build now goes by that. An instance or directory whose build still
    runs stays. So does one whose node can't say whether it does, or whose owner line can't be read: a ⚠️ once a day
    names it, and if no build uses it (its node is gone for good, say), destroy it by hand. One with no owner, left by
    v0.15.0 or older, goes as before, unless a job of such a release may still run
    ([design](design.md#which-jobs-run-side-by-side)).
  - **A build instance named by an earlier `naming.instance_prefix` is never cleaned up,** nor is a copy of one, though
    it has the build tag: a ⚠️ once a day names it. Destroy it by hand, or take the tag off a copy you want.
  - **A guest that takes a build's VMID first is left alone,** and the build tries another, three VMIDs in all. It used
    to fail.
  - **`distribute` and `restore-image` leave the disk space a running build needs,** so one may now report too little
    room while an image builds. The next `distribute` copies the image; run `restore-image` again yourself.
  - **A build under way that can't read `run.json` or write its entry there** (no quorum, say) tries for up to 5
    minutes, or for as long as it waits to publish, then stops without being recorded as failed or backed off.
  - **Staging on another build node that can't be cleared or made** is backed off for 6 hours, not recorded as a failed
    build.
  - **`pvebakery purge` names every running job,** not only one.
- **v0.15.0**: nothing to change in the site config or the tree, unless your tree has a copy of the `claude-remote`
  example (below).
  - **Security: the `claude-remote` example's launch script no longer changes, as root, a directory inside `rc`'s
    home.** `rc` could put a symlink there, and root then changed the link's target, which could have given `rc` root
    inside that guest ([GHSA-495f-8pv5-q8cp](https://github.com/sethkor/pvebakery/security/advisories/GHSA-495f-8pv5-q8cp)).
    In a copy, take `claude-remote-launch.sh` from the example in a new version of your component and recipe.
  - **Before you refresh that guest onto the new image, look at its data volume.** `/data` should be root's; `/data/rc`,
    `/data/rc/work` and `/data/log` directories, not symlinks; and `/data/.pvebakery-created` a plain file. If any
    isn't, treat the guest as compromised. If all are, that isn't proof it wasn't: `rc` could have put things back
    since. The new script stops the launch when `/data` isn't root's, or `/data/rc` or `/data/log` is a symlink, and the
    refresh then goes back to the old slot, which still runs the old script.
  - **That script also sets `/data` itself to mode 0755 at every launch,** which narrows any ACL there too. On a volume
    pvebakery made it's 0755 already. If you gave another user or service write access to `/data` itself, it loses that
    at the next launch: give it a directory of its own in `/data` instead.
  - **A VM's data volume whose `.pvebakery-created` isn't a plain file now fails the launch or refresh.** Root followed a
    link there before. Containers already refused one.
  - **Refreshes, `distribute` and `restore-image` run beside a build** until it publishes its image. Two builds still
    don't ([design](design.md#which-jobs-run-side-by-side)). So a guest with a `refreshWindow` no longer misses it
    because of a build, and a guest of the recipe being built may be refreshed twice close together: for a changed
    launch template or secret while the image builds, and onto the new image after it. A refresh whose window is open no
    longer goes ahead of the builds in line, as they wait for different locks.
  - **A parent image that a running build uses is kept** past `lifecycle.keep`, until that build ends and the next
    distribute.
  - **`run --dry-run` and the weekly summary show the running jobs too:** "running since …", beside "waiting for the
    lock since …".
  - **The node may need more memory at once:** a build's instance beside a refreshed guest's new slot.
  - **A build may wait before it publishes**, for a refresh to end. If that takes longer than `jobs.max_minutes` since
    the build began (and at least 30 minutes), its image is dropped and the next run builds again.
  - **A build reads the tree again** before it prunes old images and refreshes its guests.
  - **The build unit's start limit is 90 minutes longer** (360 minutes by default): 30 to wait for the image library,
    60 to publish. `install.sh` rewrites the units.
  - **pvebakery now makes a directory in `/etc/pve/priv/lock`**, `pvebakery-state`, while it changes a shared state file:
    usually for well under a second, and up to 30 seconds while a node deletes an old parent image. One left by a
    killed run needs no clean-up: the next job that wants it has Proxmox VE remove it, once it's 2 minutes old.
  - **`run.json` has a list, `jobs`,** and v0.14.0's four keys beside it, so a node on v0.14.0 and one on this release
    each see the other's job and wait. Between nodes that has a gap of milliseconds, as v0.14.0 reads the record and
    then writes it without a lock: upgrade every node before the next run. While jobs run on two nodes the record has
    no `node`, and v0.14.0 then says "unknown (run.json unreadable)" and starts nothing. If you go back to v0.14.0
    after a crash and it keeps saying that, with no job running on any node, delete `run.json` in `state.dir`.
- **v0.14.0**: nothing to change in the site config or the tree, unless your tree has a copy of the
  `claude-remote`, `home-assistant` or `github-actions-runner` example, or a script of yours reads `state.records`,
  `pvebakery summary`'s output or pvebakery's log lines (below).
  - **A pipeline can keep its own number of images.** `lifecycle.keep` in a pipeline file applies to its recipe only, in
    place of the distribution files'. `0` is for a pipeline that only tests: it publishes nothing, and the images it
    published before are pruned at the next distribute ([tree.md](tree.md#pipelines)).
  - **Before going back to an earlier release,** remove `lifecycle` from every pipeline file: an earlier release refuses
    it as an unknown key. An earlier release also takes a build made at `keep: 0` for a published image, so it would
    offer a guest an image that doesn't exist: give that recipe no launch template there until it has been built again.
  - **`<state.records>/<recipe>.json` can now go away.** It names a recipe's current and previous image, and is deleted
    while the recipe's keep is 0 or its newest build wasn't published. pvebakery never reads it; a script that does has
    to expect it missing.
  - **A build or a refresh that gives up waiting for the run lock is started again when the lock frees**, in its old
    place in line, if its unit would do the same: not a refresh of guests by name, or a run with another `--root` or
    `--state` ([design](design.md#waiting-for-the-run-lock)). To stop one for good, `systemctl stop` its unit while it
    waits.
  - **Every notification is also in the journal,** whatever `notify.backend` is. `pvebakery summary` now prints on
    stderr, not stdout, and the `refresh NAME: FAILED:` log lines are gone: search for the ❌ text instead.
  - **`pvebakery refresh NAME` sets a container's cores, memory or swap while it runs** when nothing else differs from
    its launch template, instead of a swap that stops it ([tree.md](tree.md#a-containers-size)). The scheduled run still
    only reports the difference.
  - **The `claude-remote` example's idle check can say idle again.** It took a file the Remote Control server keeps
    writing for a session, so it could go on saying busy with none active. In a copy, take `claude-remote-idle.sh` from
    the example in a new version of your component and recipe. The check that runs is the current image's, so the first
    refresh onto the new one may need `pvebakery refresh NAME --force`.
  - **The `home-assistant` example installs `docker-cli`**, without which its image can't be built on Debian 13, and
    both examples' `apt-get` calls now wait for apt's lock. In a copy, take the install step from the example in a new
    version of your component and recipe.
- **v0.13.0**: nothing to change in the site config or the tree, unless you have a `warm-pool` whose workers lack DHCP
  reservations, or `hooks.archive` set (below).
  - **A warm pool's new worker must be on its row's address.** It gets there only through a DHCP reservation of the row's
    `mac` to its `address`. Without one, the refresh that makes the worker now fails, removes it and stops there, naming
    the MAC and address. Before, the worker joined the pool on an address the dispatcher couldn't reach. Check that every
    row has its reservation before the pool's next refresh.
  - **A recipe's images waiting for `hooks.archive` are archived oldest first**, where they went newest first. One the
    hook doesn't take now holds back that recipe's newer ones, which stay on the nodes until it's taken, so fix a failing
    hook soon. A hook given an image it already has should exit 0 without storing it again.
- **v0.12.0**: nothing to change in the site config or the tree, unless a component leaves content under `/var/log` in a
  VM image, or your tree has a copy of the `claude-remote` or `warm-pool` example (below). The upgrade's `install.sh`
  rewrites the units.
  - **VM images no longer carry their build's logs.** The Debian, Ubuntu, AlmaLinux and Rocky Linux VM seals now empty
    every file under `/var/log` and delete the build's archived journals, which the seal meant to do before but didn't.
    A file a component puts there is now empty in the image: keep it somewhere else. Alpine VM images and containers
    already cleared theirs. An image built before the upgrade keeps its logs until it's rebuilt.
  - **A two-slots guest with a `dataVolume` keeps its `haRule`.** When the guest was the rule's only member, each refresh
    made Proxmox delete the rule, and a failed refresh could then leave the guest down. The rule now stays, naming the old
    slot until the new one takes its place; until then Proxmox refuses other guests joining it. If a rule has already
    gone, make it again by hand in Proxmox before the next refresh: a missing one still fails it.
  - **An old slot that won't start when a failed refresh puts it back:** the alert now gives the reason, and points to the
    steps in [tree.md](tree.md) if its data volume may be named for the other slot.
  - **AlmaLinux and Rocky Linux VM images:** removing `crashkernel=` from a single-quoted `GRUB_CMDLINE_LINUX_DEFAULT` no
    longer takes the closing quote with it.
  - **The `claude-remote` example's idle check says busy when it can't tell**, instead of idle. In a copy, take
    `claude-remote-idle.sh` from the example in a new version of your component and recipe.
  - **The `warm-pool` example:** a job whose output can't be written (a full data volume, say) now ends as `.failed`,
    holding its prompt, and isn't run again. In a copy, take `warm-pool.py` from the example the same way.
- **v0.11.2**: nothing to change in the site config or the tree, unless your tree has a copy of the `claude-remote`
  example (below). **If you have a two-slots guest with a `dataVolume`, upgrade before its next refresh.** The upgrade's
  `install.sh` rewrites the units.
  - **A two-slots refresh with a `dataVolume` can finish.** Earlier releases misread the ID of the task that moves the
    volume, so they took a move that had worked as failed, and then the move back too. The image was never taken, and the
    guest could be left with both slots stopped. The volume kept its data. If a guest is in that state, upgrade, then run
    `pvebakery refresh NAME`: it puts the volume back and starts the old slot, and exits 1 because the new image isn't in
    yet. Run it again to take the image.
  - **Rocky Linux VM images build again.** Since v0.9.0 the seal failed on Rocky's current cloud image with
    "crashkernel= still on the kernel command line after grubby's removal", unless the recipe had `keepKdump: true`. If
    you set that only to get past the failure, you can take it out.
  - **The `claude-remote` example's idle check can now say idle.** It always said busy once Remote Control was running,
    so a scheduled refresh never ran. In a copy, take `claude-remote-idle.sh` from the example in a new version of your
    component and recipe. The check that runs is the one in the guest's current image, so the first refresh onto the new
    one still finds it busy: run `pvebakery refresh NAME --force`, which ends its open sessions.
  - **A new example, `warm-pool`**: a dispatcher and one-shot worker VMs, each rolled back after its job. It hasn't been
    run on a real node yet.
  - An AlmaLinux or Rocky Linux VM image keeps `rpmdb.sqlite-shm` if a process still has rpm's database open when the
    image is sealed. The build log says so, and audits pass the file as before.
- **v0.11.1**: nothing to change in the site config or the tree, unless your tree has a copy of the `pve-nested` example
  (below). The upgrade's `install.sh` rewrites the units.
  - **The `pve-nested` example is now 1.0.2.** The build of a copy at 1.0.1 can fail its validate phase, because Debian
    13's postfix may write no `/etc/mailname`. Take the component and recipe at 1.0.2, or make the same change to that
    one check in a new version of your own component and recipe. Either way, name the new recipe version in your
    pipeline.
  - **A new container's `/etc/shadow` is the image's own.** Proxmox's `pct create` dates root's locked password entry
    that day, so an audit reported the file on a container launched on a later day than its image was built. The image's
    file now goes back before the first start, as its cron files do, but only if root's entry in it is `*`; otherwise
    Proxmox's file stays and an audit still reports it. A container launched by an earlier release keeps the difference
    until its next refresh.
  - **A stop during a cleanup ends the run once the cleanup is done.** v0.11.0 did this for put-backs; now a failed
    refresh's cleanup and a build's do it too. The exception is a container's refresh that fails before its swap: a stop
    there still ends the run at once, and the next run finishes the cleanup. If you run `pvebakery run` or `pvebakery
    refresh` from a unit of your own, this too needs the settings v0.11.0 asked for
    ([install.md](install.md#a-unit-of-your-own)).
    - A failed refresh that a stop interrupts this way isn't recorded as a hold, so the next run tries that image once
      more.
    - An image that was already built and tested stays recorded and published on the runner. That run copies it nowhere
      and refreshes no guests; the next `distribute` copies it.
  - **A cut-off same-identity refresh no longer leaves its guest to be stopped by HA.** If the run was killed while HA
    was shutting the guest down, the next run asks HA to keep it started, and its alert says so. If it can't read or set
    HA's state, it fails and the run after tries again.
  - **`pvebakery daily` and `pvebakery summary` exit 0 on a node that isn't the runner, even when its tree doesn't pass
    its checks.** They exited 1, so systemd showed a failed unit there. The problems are still printed to the journal,
    and the runner still alerts and exits 1. A node that can't tell whether it's the runner, or a cluster with none set,
    still alerts but now exits 0 too: watch for the alert, not a failed unit.
  - **With `hooks.archive` set, the runner keeps the baseline of every image any node still holds,** and removes none in
    a run where a node was offline or failed. Before, an image on such a node could lose its baseline and then never be
    archived. A node that is gone for good blocks that clean-up until it's removed from the cluster. An image whose
    baseline is already gone stays unarchived, with its daily alert, until you put the baseline back or delete the image
    ([design](design.md#the-archive), "Limits").
  - **An archive that times out says why:** the log and the alert include the hook's last stderr lines, as for any other
    failure.
- **v0.11.0**: nothing to change in the site config or the tree. If you run `pvebakery run` or `pvebakery refresh` from
  a systemd unit of your own, add `KillMode=mixed` to it before you upgrade, and check its `TimeoutStopSec` (below).
  The upgrade's `install.sh` rewrites pvebakery's own units.
  - **A unit of your own needs `KillMode=mixed`.** That goes for a transient one too (`systemd-run
    --property=KillMode=mixed`). With systemd's default, a stop also signals the ssh and pvesh calls a put-back is
    making, which used to ignore it and no longer do, so the put-back it lands in fails. As before, the unit also needs
    the `TimeoutStopSec` pvebakery's own have ([install.md](install.md#a-unit-of-your-own)): systemd's default is
    usually 90 seconds, and it kills a put-back that takes longer.
  - **A stop during a put-back ends the run once the put-back is done,** and so does one while a container that failed
    its first launch is being parked. It used to be lost: the run went on to the next guest until systemd killed it.
    The stop's alert says what the put-back would have reported.
  - **A failure whose put-back a stop lands in isn't recorded as a hold**, so the next run tries that image once more.
- **v0.10.0**: nothing to change in the site config or the tree. The new hooks are optional, and without them the
  lifecycle prunes as before. If your tree has a copy of the `claude-remote` example, update it (below).
  - **An archive for the images the lifecycle prunes.** Two new optional hooks, `hooks.archive` and `hooks.restore`
    ([hooks](#hooks); [design](design.md#the-archive)), and a new command, `pvebakery restore-image <image>`. With
    `hooks.archive` set, an image the lifecycle prunes is deleted only once the hook has exited 0 for it; until then
    every node keeps it and the next distribute tries again. The hook runs under coreutils' `timeout` on its node,
    with its image's baseline on that node.
  - **AlmaLinux and Rocky Linux VM images hold no `rpmdb.sqlite-shm`.** The seal removes the one the build's own reads
    of rpm's database left. A guest's first `rpm` makes it again, which the v4 baseline's `# skip-shm:` rule passes as
    before.
  - **`agentPermissive: false` is recorded in the manifest.** A VM image built with the flag has
    `"agentPermissive": false` in its manifest; one built without it has no such key. A tool that reads manifests
    with a fixed set of keys should accept it.
  - **`examples/claude-remote`'s health check reads `claude auth status --json`.** It passes without checking the
    server only on an explicit "not logged in" or an expired login, and a failing `ip route` no longer ends it. A copy
    in your tree keeps the old check until you copy `claude-remote-check.sh` again.
- **v0.9.1**: nothing to change in the site config or the tree. An outside audit of v4 baselines should take the new
  `-shm` content check (below).
  - **rpm's `-shm` passes an audit only with an empty WAL index's bytes.** The v4 baseline's `# skip-shm:` rule (rpm's
    `rpmdb.sqlite-shm` on AlmaLinux and Rocky Linux VMs) now also requires the file's content to be exactly the index
    SQLite makes over an empty WAL, not only its type, mode, owner and group ([design](design.md#build)). Baselines and
    the format number are unchanged, so existing images audit as before unless their `-shm` holds other bytes. An
    audit written to v4's rule as v0.7.0 to v0.9.0 published it still passes the file on metadata alone until it
    copies `integrity.wal_index_empty`.
  - **AlmaLinux and Rocky Linux VM images drop the parent's stale boot loader entry.** After the old kernel's removal,
    the build deletes every `/boot/loader/entries/*.conf` whose kernel isn't in `/boot` (the parent image's, named for
    its machine-id, stayed behind before), and fails if one is left or none names the kernel the image boots.
- **v0.9.0**: nothing to change in the site config or the tree, unless an `onDemand` launch template sets
  `secretRotation` or `refreshWindow`, or your tree has a copy of the `claude-remote` example (below). The upgrade's
  `install.sh` rewrites the units.
  - **`onDemand` templates refuse `secretRotation` and `refreshWindow`.** Neither had any effect there: the scheduled
    run leaves an on-demand guest alone, and a refresh by name ignores the window. `check` now fails such a template;
    remove the two keys.
  - **A passing health check's stderr is logged only on request.** A new launch-template key,
    `healthCheck.logPassing` (default `false`), logs a passing check's last stderr line to the journal or `run.log`;
    before, every template's was logged, so a check that prints a token on stderr left it there. A tree copied from
    the `claude-remote` example should set it, as the example now does, and take the example's new
    `claude-remote-check.sh`: it still passes when api.anthropic.com doesn't answer, but now fails when the slot can't
    resolve names or reach its default gateway.
  - **Debian and Ubuntu VM images keep only the kernel they boot.** When a build's upgrade brings a newer kernel than
    the parent's, the build restarts into it and purges the older kernel's packages (images, modules, headers), never
    the metapackages; a build fails if the newest kernel isn't the one it boots. During `apt full-upgrade` the guest
    agent's restart is held back, so the build's own agent isn't restarted under it.
  - **AlmaLinux and Rocky Linux VM images drop `crashkernel=`.** With kdump masked (v0.7.0), the seal now also removes
    `crashkernel=` from the kernel command line, giving its reserved memory back. A new recipe key, `keepKdump: true`,
    keeps both kdump and `crashkernel=`; `check` accepts it only on `almalinux-10-genericcloud` and
    `rocky-10-genericcloud`. v0.7.0's "no flag to keep kdump" no longer holds.
  - **cloud-init's `30-cloud-init-ip6-addr-gen-mode.conf` is audited again.** The EL seal writes it with cloud-init's
    own content, so it's in those images' baselines instead of skipped (v0.7.0): an audit you run yourself now
    compares its content.
  - **New, optional: `agentPermissive: false`.** On an AlmaLinux or Rocky Linux VM recipe, the seal puts the guest
    agent's packaged allow-list back (no `guest-exec`) and removes the permissive `permissive_qemu_ga` SELinux module;
    `check` allows it only with a `template` launch template. Every other EL VM image's `/etc/sysconfig/qemu-ga` now
    carries one `#pvebakery: FILTER_RPC_ARGS=...` comment line, the package's list as it shipped.
  - **`check` warns about a newer image's expected secrets.** For an unpinned `two-slots` or `same-identity`
    template, where this node's published manifests can be read, `check` warns when the recipe's newest published
    image is of another version than its pipeline builds and expects a secret the template doesn't supply. A warning
    only, never a failure.
- **v0.8.0**: nothing to change in the site config or the tree, unless a recipe on an AlmaLinux or Rocky Linux
  parent relies on Cockpit's web console, or a `keepAutoUpdates` Alpine build can't make its apk job non-executable
  (below). The upgrade's `install.sh` rewrites the units.
  - **Cockpit off in AlmaLinux and Rocky Linux VM images.** Their seal now disables and masks `cockpit.socket`, so a
    guest built with this release no longer listens on 9090/tcp (Rocky Linux's GenericCloud image enabled it). To
    keep the web console, set `keepCockpit: true` in a new recipe version; `check` accepts it only on
    `almalinux-10-genericcloud` and `rocky-10-genericcloud`. A component that writes its own
    `/etc/systemd/system/cockpit.socket` now fails the seal, since that unit can't be masked. An image built before
    this release keeps the socket until it's rebuilt.
  - **Alpine's package index is signature-checked.** The apk family's security index reads each repository's
    `APKINDEX.tar.gz` only once its RSA signature verifies against one of Alpine's three package signing keys, pinned
    in `lib/pvebakery/keys/`. An index that fails is reported as unreadable, never as "no fixes". If Alpine signs with
    a key added after this release, its indexes are refused until a release pins that key.
  - **The apk hold fails closed.** A `keepAutoUpdates` Alpine build whose apk periodic job can't be made
    non-executable now fails its test stage, where before it passed with the job still live.
  - **New, optional: expected secrets.** A recipe version may list `expectsSecrets`, and `check` then fails a
    `two-slots` or `same-identity` launch template that runs it without supplying each one; a template names a secret
    that something else puts in place in `secretsSuppliedElsewhere` ([tree](tree.md#expected-secrets)). A tree that
    uses neither is unchanged.
  - **New example: `home-assistant`**, Home Assistant's container image under Docker in a Debian 13 VM, with its
    configuration on a data volume.
- **v0.7.0**: nothing to change in the site config or the tree, unless something outside pvebakery reads its integrity
  baselines (below). The upgrade's `install.sh` rewrites the units.
  - **Baseline format v4, for AlmaLinux and Rocky Linux VM images only.** Their rpm database is SQLite in WAL mode,
    and its `rpmdb.sqlite-shm` changes on first boot. A new baseline names that one file on a `# skip-shm:` line. An
    audit passes it only as a regular file with its database's mode, owner and group, without comparing its content
    ([design](design.md)). Every other baseline stays v3, unchanged. An audit that reads only v1 to v3 refuses a v4
    baseline rather than misreading it: teach your own audit v4 before you build an EL image with this release. An
    image built before it keeps its v3 baseline until it's rebuilt.
  - **Fewer first-boot reports.** An Alpine VM's `/etc/udev/rules.d/70-persistent-net.rules`, and on AlmaLinux and
    Rocky Linux cloud-init's `/etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf`, are now skipped. The
    EL seal writes `/etc/locale.conf` (`LANG=en_US.UTF-8`) when it's missing, so the file is in the baseline and
    stays audited. It also masks `kdump.service` in every AlmaLinux and Rocky Linux VM image, kdump installed by a
    component included, so first boot doesn't build a kdump initramfs under `/boot`; a component that writes its own
    `/etc/systemd/system/kdump.service` fails the seal, since that unit can't be masked. There's no flag to keep kdump, and
    `crashkernel=` stays on the kernel command line, so its reserved memory isn't given back.
  - **The `pve-nested` example is now 1.0.1.** Its postfix no longer carries the build instance's name: `main.cf`
    names no `myhostname`, so postfix uses the running guest's hostname, and `/etc/mailname`, if postfix writes one,
    says `localhost`. A tree copied from it keeps the old behaviour until you take the change.
- **v0.6.0**: nothing to change in the site config or the tree, unless your tree has a copy of the `pve-nested`
  example (below). The upgrade's `install.sh` rewrites the units.
  - **A new launch-template key, `onDemand`** (boolean, default `false`), for a same-identity VM that should stay off
    between uses, such as a nested Proxmox VE test node ([On demand guests](tree.md#on-demand-guests)). `pvebakery refresh <name>` makes it, or
    swaps it onto a fresh root disk from its target image even when it already runs that image, then starts and
    health-checks it. The scheduled run and a build's refresh leave it alone, stopped or running, even when a new
    image has arrived; the next refresh by name takes the new image. It's never started at boot (`onboot` goes off at
    its next refresh by name) and never held. `check` accepts it on same-identity VMs only, and not together with
    `ha`. pvebakery has no stop command for it: stop the guest yourself (`qm shutdown`) when you're done with it.
  - **The `pve-nested` example now sets `onDemand: true`.** A tree copied from it before this release keeps its
    current behaviour (refreshed on each new image, started at boot) until you add the key; once you add it, new
    images no longer refresh the guest, so refresh it by name for each test.
  - **`pvebakery notify [--alert] TEXT`**, a new command: posts TEXT the way the jobs post (`notify.backend`), as an
    alert with `--alert`. A re-apply unit that gives up because the after-readback hook stayed busy (exit 75) for 30
    minutes now uses it to post an alert, where before it ended silently in the journal.
- **v0.5.0**: nothing to change in the site config or the tree, unless a guest's commands rely on the guest agent's
  umask, or `guest.config_dir` is one of Alpine's system directories (below). The upgrade's `install.sh` rewrites the
  units. From this release on, the release you upgrade from can be put back with `install.sh --rollback`, and
  pvebakery can be removed with `install.sh --uninstall` and `pvebakery purge` ([install.md](install.md#rolling-back)).
  - **`install.sh --rollback [X.Y.Z]`** goes back to an older release still in `/usr/local/lib/pvebakery`: the
    release before by default, on this node, then, after asking, on every node on a newer one (`--all-nodes`: without
    asking; `--this-node`: this node only). It uses the site config the units name, and replaces the commands typed
    by hand on every node, which stay only for going back to 0.2.0 or earlier. `pvebakery install-nodes --rollback
    X.Y.Z` does the other nodes.
  - **`install.sh --uninstall`** removes pvebakery's own files from this node and, after asking (`--all-nodes`:
    without), from the cluster's other nodes: the units and timers it wrote, `/usr/local/sbin/pvebakery` and the
    secret-source wrappers, and every release in `/usr/local/lib/pvebakery`. It keeps the site config, the tree, the
    state and secrets, the datasets and storage, the images and the guests, and refuses while a job runs
    ([Uninstalling](install.md#uninstalling)).
  - **`pvebakery purge [--storage] [--state] [--yes]`** removes what pvebakery made beside its software:
    `--storage`, the `pvebakery` Proxmox storage, then each online node's dataset with the images in it; `--state`,
    `/etc/pve/priv/pvebakery`, the secret sources' credentials included. It does the storage first and asks before
    each part (`--yes`: without). It refuses while an image job runs, while any guest's config names the storage,
    and for a dataset that isn't pvebakery's alone. It never touches guests, their disks, the site config, the tree
    or the software ([Removing the storage and the state](install.md#removing-the-storage-and-the-state)).
  - **README's "Try it" ends with a teardown**: stop and destroy its two VMs, `pvebakery purge --storage --state
    --yes`, then remove the site config and the tree. CI runs it with the rest of the walkthrough.
  - **New built-in parents**, each with disabled example recipes and pipelines that `init` leaves out by default:
    Ubuntu 26.04 LTS (`ubuntu-26.04-server-cloudimg`, `ubuntu-26.04-standard`, with its own security index
    `ubuntu-resolute-security`), Rocky Linux 10 (`rocky-10-genericcloud`, `rocky-10-standard`) and Alpine
    (`alpine-3.25-cloudinit`, `alpine-3.24-standard`) on a new `apk` package family (apk-tools, OpenRC, BusyBox),
    with OpenRC-aware seals and baselines.
  - **VM scripts run under `umask 022`**, whatever the guest agent's. That covers a launched VM's `launchCommand`,
    `healthCheck`, `handoverCheck`, `idleCheck` and the data-volume mount too: on an EL guest, a file they create
    without a `chmod` is now 0644 where it was 0600. Secrets still get their own mask. Add a `chmod` (or a `umask`)
    to any such command whose files must stay private.
  - **EL containers keep the units their build enabled**: the rpm family's container seal pins them in a systemd
    preset of its own, so the first boot's presets don't turn them off.
  - **The baseline walks only the paths the image has** (Alpine's container template has no `/boot`).
  - **`check` refuses more:** a `guest.config_dir` of `/etc/apk`, `/etc/conf.d`, `/etc/crontabs`, `/etc/local.d`,
    `/etc/periodic` or `/etc/runlevels` (apk's keys and repositories, OpenRC's service settings, runlevels and
    `local.d` scripts, BusyBox crond's crontabs and periodic jobs), now among the directories the baseline never
    skips. (Added to these notes after the release.)
  - **`install.sh` keeps the release of a running job started with a `-X` or `-W` option whose attached value ends in
    X or W** (`python3 -Xpycache_prefix=/x/X …`, `-WX`). Before, it could remove that release while the job ran.
- **v0.4.2** (fixes): nothing to change in the site config or the tree, unless a `two-slots` template with a
  `dataVolume` should keep rotating its secrets by itself: set `secretRotation: auto` on it
  ([Secret rotation](#secret-rotation)). The upgrade's `install.sh` rewrites the units.
  - **Two-slots templates with a `dataVolume` default to `secretRotation: notify`**, as `same-identity` does, not
    `auto`: their handover stops the guest for a minute or two while the volume moves, so a changed secret is no longer
    applied by itself. The scheduled run posts a ⚠️ a day and `pvebakery refresh <name>` applies it; set
    `secretRotation: auto` on the template to keep the old behaviour. The daily template-drift warning for such a guest
    says a refresh means a minute or two down, not "no downtime".
  - **The build and refresh units' `TimeoutStopSec` grows from 40 to 61 minutes**, so a data volume put-back is never
    killed half done; another node therefore treats a stopped job's run record as stale 21 minutes later.
  - **A two-slots refresh refuses, changing nothing, when no slot holds `scsi1` but one holds an `unusedN` volume**, and
    a slot holding a disk on any bus is never destroyed.
  - **On AlmaLinux, the build's `dnf upgrade` upgrades `qemu-guest-agent` last**, on its own and without its
    scriptlets, so its restart can't stop the build; the image still gets the newest agent. Build and test instances
    wait for cloud-init's first boot to finish before their first step: one that outlasts the 900 s agent wait fails
    the build at `boot` with `cloud-init still running`.
  - **The idle check's log names both causes for exits 124 and 137**: 124 is the guest-side `timeout`'s stop after
    100 s or the check's own 124; 137 is a SIGKILL after it ignored the stop, or one from elsewhere. v0.4.1 logged "no
    answer in 100 s" for 124. A guest is still busy either way.
  - **A passing health check's last stderr line is logged** ("health check passed, and said: …"), for every guest:
    don't print a secret on a health check's stderr. Releases after v0.8.0 log it only for a launch template that sets
    `healthCheck.logPassing: true`.
  - **examples/claude-remote: `claude-remote-check` passes, and says why, when Anthropic's API doesn't answer or
    `claude auth status` says nobody is logged in**; either used to fail the new slot and the put-back's check at every
    run. Copy the new script if your tree is based on the example.
- **v0.4.1** (fixes): nothing to change in the site config or the tree.
  - **An AlmaLinux VM image keeps only the kernel it boots.** When the build's upgrade installs a newer kernel, the
    build instance restarts into it (unless it already runs it) and the parent's kernel packages are removed, so the
    image no longer carries a kernel it never boots, and the CVE scan no longer counts that kernel's fixed CVEs
    (https://github.com/sethkor/pvebakery/issues/135). The build fails if `grubby` is missing, if the running kernel
    isn't the bootloader's default and the newest installed, or if the removal takes any other package.
  - **`pvebakery refresh GUEST` (without `--force`) exits 3 when a guest named was busy** (its `idleCheck`) and wasn't
    refreshed, and says so on stderr; it used to exit 0. A failure still exits 1. A script that runs `refresh GUEST` and
    treats any non-zero exit as a failure should accept 3, and a systemd unit that runs it now ends failed. The
    scheduled refresh (no names) is unchanged.
  - **An `idleCheck` runs under a guest-side timeout** (100 s, where the guest has `timeout`), so a check that hangs no
    longer stays running in the guest after each run. It still counts as busy, logged as "no answer in 100 s".
  - **A failed component step's ❌ shows stdout's last lines too** (apt's and dpkg's progress left out, unless that's all
    there is), then stderr's, and its first line names the step's log file on the node.
  - **AlmaLinux build instances load the guest agent's SELinux module before lifting its allow-list**, and retry when
    the load fails; the agent's restart is queued so an early-boot copy can't hang on it.
  - **two-slots data volumes:** a slot holding an `unusedN` or other extra disk is never destroyed (the refresh fails
    naming it); a slot that was already running isn't relaunched on a put-back; the image is checked on the volume's
    node before the idle slot is destroyed.
  - **`install.sh` keeps the release of a running job started with `python3 -IW …`, `-IX …`, `--check-hash-based-pycs …`
    or a plain `python`**, where it used to misread the command line and could prune it. pvebakery's own units never
    start it that way.
  - **`pvebakery plan` and `run --dry-run` say `unverified (…)`** for a source whose checksum signature didn't verify,
    rather than `unreachable (Unverified: …)`; the daily "unverified" alert also names a local cause (`sqv` missing or
    timing out, a bad shipped keyring).
- **v0.4.0** (AlmaLinux 10, signed checksum files, `init`): rename a site source whose name starts with `almalinux-`,
  and change a `guest.config_dir` or `dataVolume.mountPoint` that's now a system directory (below); otherwise nothing
  to change in the site config or the tree (`install.sh` adds `sqv` where a node lacks it).
  - **Every node needs `sqv`** (`/usr/bin/sqv`): Ubuntu's `SHA256SUMS` and AlmaLinux's `CHECKSUM` are used only once
    it has checked their signatures by the distribution's pinned key. Proxmox VE 9 has it; `install.sh` installs it
    where it's missing. Debian signs no `SHA512SUMS`, so its parents rest on HTTPS alone, as before.
  - **A checksum file whose signature doesn't verify fails that parent** (missing signature, another key's, `sqv`
    missing or failing): the cache keeps the builds it has, a build fails at setup, nothing downloads. It warns as
    "unverified" on its first failure, once a day; an unreachable source still waits for `warn.source_down_days`.
  - **`check` refuses more:** a site source named `almalinux-…` (reserved, as `debian-` and `ubuntu-` are), and a
    `guest.config_dir` of `/etc/dnf`, `/etc/pki`, `/etc/qemu-ga`, `/etc/rpm`, `/etc/sysconfig`, `/etc/yum` or
    `/etc/yum.repos.d`, now among the directories the baseline never skips, and a `dataVolume.mountPoint` on or under
    `/var/lib/dnf` or `/var/lib/rpm`.
  - **AlmaLinux 10 parents:** `almalinux-10-genericcloud` (VM) and `almalinux-10-standard` (container), on the new
    `rpm` package family, with the `almalinux-security` index and the `almalinux-oval` CVE scan; the `hello` and
    `hello-ct` examples gain `hello-almalinux` and `hello-ct-almalinux` recipes and pipelines. The build instances'
    user data now lifts EL's guest-agent RPC filter and makes `virt_qemu_ga_t` permissive; on Debian and Ubuntu those
    steps do nothing.
  - **A built-in parent no recipe in the tree names loses every build `pvebakery cache` recorded,** on every node,
    at the next `distribute` (logged once per parent); one a recipe names keeps its newest `keep`, as before. A file
    `cache` never recorded (a template fetched by hand) is only trimmed to `keep`.
  - **New:** `pvebakery init [--example NAME]` writes the site config (and an example tree) on a new install and
    never over one that's there; `idleCheck` on a two-slots or same-identity launch template, with
    `pvebakery refresh --force NAME` and `hints.refresh_force`; `dataVolume` on a two-slots template (needs
    `healthCheck.baked`, not with `readBack`), handed over at each refresh; `examples/claude-remote`.
  - **Build and test instances wait until `guest-exec` runs a command,** not only for the agent's ping.
  - **`install.sh`'s prune counts only root's processes running the entry** (its `argv[0]`, or a `python3`'s script).
    **New images clear a setuid or setgid bit on `guest.config_dir`.**
- **v0.3.1** (fixes): nothing to change in the site config or the tree (except a copy of `examples/labgate`).
  - **New images make `guest.config_dir` 0755 and root's, and their integrity baseline records it,** so an audit
    reports a later change to its mode or owner. A component that set another mode or owner on it now gets 0755
    root's; a symlink or file at that path fails the build. Images built before this keep skipping the entry.
  - **`install.sh` never prunes a release a running pvebakery process was started from.** When one was started
    through `current` or `/usr/local/sbin/pvebakery`, so its release can't be read, it skips the prune that time
    and names the pids; an install once none runs that way prunes.
  - **`install.sh --with-op` removes the keyrings, debsig policy and repository file it added when `apt-get` fails,**
    so a rejected key no longer breaks every later `apt-get update` on that node. Files an earlier run left stay.
  - **A same-identity VM's refresh checks the image copy it uses:** on the node the VM runs on now for a swap, on the
    template's node for a first creation. A bad copy on the template's node no longer holds a swap that doesn't use it.
  - **Output the guest agent cut short is refused where it's parsed:** the build's package list and a refresh's
    reads of guest files fail their step, and the CVE scan records unknown. **Ubuntu's OVAL scan records unknown**
    when no notice says "No subscription required" (Canonical rewording it), rather than counting free fixes as Pro.
  - **A container build's ssl-cert purge also removes an older `naming.unit_prefix`'s `-early.conf` drop-in,** when
    it's pvebakery's unchanged text; edited ones and the site's own stay.
  - **`check` names unknown keys deeper in a document** (component parameters and steps, launch template secrets and
    files, warm pool workers, …) beside the first other problem, rather than once that's fixed. Which lines it gives
    changes, not whether a tree passes.
  - **A baseline with no link rules has `# skip-link:` with nothing after the colon,** no trailing space: an audit
    tool of your own that compares that line exactly should accept both.
  - **`check` and a `file` secret source refuse malformed YAML as "not YAML",** naming the file: a control
    character, nesting a few hundred levels deep, or a tag on a value it can't be (`!!int x`) used to end `check` with
    a traceback or a resolve with an unexplained error.
  - **`examples/labgate` makes its gateway user with UID and GID 640** before labgate's `install.sh`, so every image
    owns the data volume the same way. A tree copied from the example before this: copy the component's new `User`
    step too ([its README](../examples/labgate/README.md)).
- **v0.3.0** (installing on a cluster): nothing to change in the site config or the tree.
  - **The site config's default path is now `/etc/pve/pvebakery/pvebakery.yaml`,** one file for every node;
    `/etc/pvebakery/pvebakery.yaml` is still read when that isn't there. To move it:
    [install.md, "Moving the site config to /etc/pve"](install.md#moving-the-site-config-to-etcpve). The units no
    longer name a config at a default path, so install this release on every node before moving it.
  - **`install.sh` installs on the cluster's other nodes too,** after asking (`--all-nodes`: without;
    `--this-node`: only here), through the new `pvebakery install-nodes [NODE ...]`, and enables the timers at once.
    It needs running again once the site config is written only if that sets `naming.unit_prefix` or
    `jobs.max_minutes`, or lives outside the default paths ([install.md](install.md#the-site-config)).
  - **Secret sources:** `install.sh` installs the reference wrappers into `/usr/local/sbin`; new
    `pvebakery secret-source set-credential SOURCE` and `pvebakery secret-source check`; `--with-op` adds 1Password's
    apt repository and `op` ([secret-sources.md](secret-sources.md#setting-one-up)).
  - **Release skew:** the weekly summary names each node on another pvebakery release than the runner's
    ([design](design.md#release-skew)).
- **v0.2.0** (secret sources, phase 1):
  - **A missing `secrets.dir` file now fails a launch or refresh before the guest is touched,** rather than partway
    through.
  - **A refresh by name now applies a changed or removed `secrets.dir` file,** swapping the guest onto the same
    image ([Secret rotation](#secret-rotation)). A guest with no fingerprint record yet swaps once on its first
    refresh by name.
  - **`two-slots` guests default to `secretRotation: auto`, and `same-identity` ones to `notify`.** This includes
    plain `secrets.dir` files: a changed file is now applied, or warned about, by the scheduled run
    ([Secret rotation](#secret-rotation)). Set `secretRotation: manual` on a launch template to keep today's
    behaviour.
  - **The first scheduled run records baselines** for existing guests, with one notice and no swaps. Before
    upgrading, or right after, refresh by name any guest whose secrets may have changed since it was last refreshed.
- **v0.1.3**: one thing may need changing.
  - **A `dataVolume.mountPoint` over the system's own directories** (on or under `/bin`, `/boot`, `/dev`, `/etc`,
    `/lib`, `/lib32`, `/lib64`, `/libx32`, `/proc`, `/run`, `/sbin`, `/sys`, `/usr` and a few under `/var`, or on
    `/root`, `/tmp`, `/var` and its usual top folders themselves) is now refused by `check`: move it, to `/srv/<app>`
    or `/var/lib/<app>`, say ([tree.md](tree.md#launch-templates)).

  New: an image a guest still runs is never pruned, and `lifecycle.keep` is optional, 5 when no distribution file
  sets one. A pruned image now waits in the runner's recycle bin for `lifecycle.recycleDays` (default 7; `0` turns it
  off), so the runner's storage holds up to a week of pruned images more than before; a build that needs the
  room empties the bin early, oldest first ([tree.md](tree.md#distribution)).
  While the prune is held because the guests' images can't all be read, `distribute` posts a daily ⚠️ alert.
- **v0.1.2**: two things may need changing.
  - **A launch template secret, or a `files` path under `guest.config_dir`, named like code** (`bin`, `sbin`, `lib`,
    `lib32`, `lib64`, `libx32`, `libexec`, any case, as any part of the path) is now refused by `check`: rename it.
    The integrity baseline never skips such a path, so an audit would report it as drift every time
    ([tree.md](tree.md#launch-templates)).
  - **Baselines are now format v3** (their first line says `v3`, the manifest's `baseline.format` 3). An audit tool of
    your own must accept v3 and apply each baseline's own version's rules: v3's never skip a path under a directory
    named like code, v2's have no such rule.

  New: [`jobs.max_minutes`](#jobs), the longest a build or a refresh is meant to run, not an exact cap (default 240,
  as before; after changing it, run `install.sh` again on every node). A run record now counts as held until its
  unit's start and stop limits have passed, not after 4 hours, so a node that became the runner never starts a job
  beside one still finishing. `check` reports every problem it can find in one run, then exits non-zero.
  `baselineSkip` takes `*` and `?` in folder names below `guest.config_dir` ([tree.md](tree.md#recipes)); a folder
  named like code is still refused.
- **v0.1.1**: bug fixes, nothing to change. A same-identity container refresh now gives the guest a fresh
  machine-id and snakeoil key pair, as `pct create` does, instead of the image's; a VM's first secret no longer
  leaves `guest.config_dir` readable only by root. Refresh guests to pick both up.
- **v0.1.0**: the first release. Nothing to upgrade from.

## Not configurable (yet)

These are fixed in the code today; each is a candidate for a setting:

- The build instances' cloud-init user data (`naming.snippet` names its file, pvebakery writes it): a build that
  needs more at first boot (an apt proxy to install the guest agent, say) can't add it yet.
- The parent images (Debian 13's, Ubuntu 24.04's, Ubuntu 26.04's, AlmaLinux 10's, Rocky Linux 10's and Alpine 3.25's
  cloud images for VMs, Proxmox VE's `debian-13-standard`, `ubuntu-24.04-standard`, `ubuntu-26.04-standard`,
  `almalinux-10-default`, `rockylinux-10-default` and `alpine-3.24-default` templates for containers) and their
  security indexes (Debian's for the Debian parents, `ubuntu-security` for Ubuntu 24.04's, `ubuntu-resolute-security`
  for Ubuntu 26.04's, `almalinux-security` for AlmaLinux's, `rocky-security` for Rocky Linux's, `alpine-3.25-security`
  and `alpine-3.24-security`, each Alpine release's secdb, for Alpine's), and the keys their checksum files are checked
  against: Ubuntu's `SHA256SUMS` and AlmaLinux's and Rocky Linux's `CHECKSUM` are used only once `sqv` has checked
  their signatures by the distribution's key, pinned by fingerprint in the parent's descriptor and shipped in
  `lib/pvebakery/keys/`, and Alpine's cloud image, which is signed itself, is downloaded only once `sqv` has checked
  its signature the same way (and each Alpine `APKINDEX` its security index reads beside secdb is read only once
  its RSA signature verifies against Alpine's keys, pinned in `integrity.APK_KEYS` and shipped there too);
  Debian signs none, so its `SHA512SUMS` rests on HTTPS alone ([threat model](threat-model.md)). The other dependency
  sources are the site's: [`sources`](#sources).
- Build instances and guests: CPU type `host`, SCSI controller `virtio-scsi-single`, OS type `l26`; containers
  unprivileged with `nesting=1`.
- The CVE scanner in each test instance: each parent's own (`debsecan` for both Debian parents, `oscap` with
  Canonical's USN OVAL for the Ubuntu parents (each release's own file), `oscap` with AlmaLinux's ALSA OVAL for both
  AlmaLinux parents, the instance's own `dnf updateinfo` for both Rocky Linux parents, which records `remote` as
  unknown, and the instance's installed packages against Alpine's secdb for both Alpine parents, which records `high`
  and `remote` as unknown). A parent with none records its images' CVEs as unknown. `oscap` with the USN OVAL
  needs a test instance of at least 2048 MiB (`memoryMiB`, [tree.md](tree.md#infrastructure)): `check` refuses less
  for a VM and warns for a container.
- Time limits: the parent cache gets 600 s per run (each download at most 300 s), `storage` 300 s for all nodes,
  a build waits up to 30 minutes for a build slot, and a refresh for the image library
  ([which jobs run side by side](design.md#which-jobs-run-side-by-side)), then exits and is started again when the lock frees if
  its unit can repeat it ([waiting for the run lock](design.md#waiting-for-the-run-lock)), a pipeline that
  failed waits 6 h before the daily run tries it again, and HTTP requests, notifications and `runner.check` time out
  after 20, 20 and 30 s.
- A build that has its tested image ready waits for the image library until `jobs.max_minutes` after it began, and at
  least 30 minutes; its unit then has at least 60 minutes left to publish it, if the image was ready within
  `jobs.max_minutes`, not counting a wait for room beside another build.
- Free space: a build needs 10 GiB plus twice the recipe's `rootDiskGiB` free on its build node, and 10 GiB plus
  `rootDiskGiB` on the runner when that's another node ([tree.md](tree.md#recipes)), besides what other running builds
  keep there. It waits up to 30 minutes for room beside another build. Images are amd64 only.
- The systemd units' schedules and timeouts are `pvebakery units`' (`install.sh` writes them:
  [install.md](install.md#what-installsh-installs)), except the timers' zone, [`timezone`](#timezone), and the build
  and refresh units' start limit, which follows [`jobs.max_minutes` and `jobs.max_builds`](#jobs).
