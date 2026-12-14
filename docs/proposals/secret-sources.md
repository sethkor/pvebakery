# Design: secret sources (#32)

Status: proposal. Nothing here is implemented yet; once it is, the user-facing parts move into
[config.md](../config.md), [tree.md](../tree.md), [design.md](../design.md) and [threat-model.md](../threat-model.md),
and this page goes.

## Summary

A launch template's `secrets` entry (and a pipeline's `testSecrets` entry) can name a **secret source** and a
**ref** instead of a file in `secrets.dir`. The source is set up once in the site config as a `command`: an argv run
as root on the runner, with the ref as an argument, that prints the value on stdout. pvebakery resolves each of a
guest's secrets **once per launch or refresh, before anything about the guest changes**, then writes it into the
guest exactly as a `secrets.dir` file is written today. The guest side doesn't change.

Rotation works with a refresh asked for by name. pvebakery records a keyed fingerprint of each secret it wrote into a
guest. `pvebakery refresh <name>` on a guest that is already on its target image resolves the secrets again. If any
fingerprint differs, the refresh counts that as drift and swaps the guest onto the same image (rebuild, don't patch),
as it already does for template drift. The daily run checks for rotations only where a template's
`secretRotation` asks it to: `auto` for cattle, `notify` for pets.

What it takes:

- **Site config:** `secrets.sources`, next to the existing `secrets.dir`.
- **Tree:** one new entry form, `{source, ref, as}`.
- **Code:** a new module (`secretsrc`), plus small changes where secrets are read today: `guest`, `containers`,
  `launch`, `configdrift`, `pipeline` and `dryrun`.
- **Not added:** no manager API client and nothing from pip. 1Password, Vault and Bitwarden are wired up by a line
  of config and, where the CLI needs its token in the environment, a five-line wrapper script.

## Goals and non-goals

Goals:

- One copy of each credential: the manager's. `secrets.dir` stays for what pvebakery itself writes (host keys,
  read-back keys) and for sites that don't use a manager.
- A refresh brings a guest's secrets to the manager's current values. A rotated credential is applied by
  `pvebakery refresh <name>`, with no copy by hand.
- Guests never hold a manager token and never need a manager CLI in their image.
- A secret that can't be resolved fails the launch or refresh **before the guest changes**.

Non-goals (for now):

- Applying a rotation in place to a running guest. See [Rotation: cattle and pets](#rotation-cattle-and-pets).
- A built-in client for any manager (`type: onepassword`). See [Deferred](#deferred).
- Sources for `hostKey`, `readBack` or `files[].from`. These are written by pvebakery, or are public keys; they stay
  in `secrets.dir`.
- Changing anything inside the guest: the path (`<config_dir>/secrets/<name>`), the owner (root) and the modes (the
  directory 0700, each file 0600) stay as they are.

## Site config: `secrets.sources`

The sources go under the existing `secrets` key, not a new top-level `secret_sources`, so everything about secrets
is in one place:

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
      argv: [/usr/local/sbin/pvebakery-aws-sm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/aws/config}   # optional, non-secret
```

- **Checked like the other keys.** `config.CONFIG` gains `"secrets.sources": ({}, "secret_sources")`, checked in
  `_cfg_secret_sources` the same way `_cfg_sources` checks `sources`: strict keys, a name matching `config.NAME`,
  and a `type` from `SECRET_SOURCE_TYPES`: `command`, or `file` for testing
  ([below](#the-built-in-file-type-for-testing)).
- **`argv` follows the `hooks.*` rules** (the existing `argv` check): an absolute path first, one-line strings, and
  the fields `{ref}` and `{guest}` (the launch template's or pipeline's name, for the manager's audit log). `{ref}` must appear at least once, as a whole argument, so a ref is never split or
  pasted into another word.
- **`env` (optional)** adds non-secret variables to the fixed environment, such as config paths (`AWS_CONFIG_FILE`,
  `AZURE_CONFIG_DIR`, `VAULT_ADDR`) and a proxy (`HTTPS_PROXY`). Names are upper-case letters, digits and `_`, and
  values are one line. `check` refuses names that look like a credential (containing `TOKEN`, `SECRET`, `PASSWORD`,
  `PASSWD`, `KEY` or `CREDENTIAL`), unless they end `_FILE`, `_PATH` or `_DIR` and so point at a file rather than
  hold a value (`SOPS_AGE_KEY_FILE`), and names that change how a program loads (`LD_*`, `PYTHON*`, `PATH`, `HOME`):
  `pvebakery.yaml` isn't in `/etc/pve/priv`, and it often lives in git.
- **Trusted as code.** Like `hooks.*` and `notify.command`, a source runs as root and is as trusted as the config
  itself.

## Tree: the new entry form

```yaml
# launch-templates/app.yml
secrets:
  - app.env                                          # a file in secrets.dir, as today
  - {from: deploy/app-key, as: deploy_key}           # a file under secrets.dir, as today
  - {source: op, ref: "op://<vault>/<item>/<field>", as: db-password}

# pipelines/app.yml
testSecrets:
  - test-token                                       # a file in secrets.dir, as today
  - {source: op, ref: "op://<vault>/<test-item>/<field>", as: api-token}
```

`schema.secret_source(s)` returns a small tuple, either `("file", path, name)` or `("source", source, ref, name)`,
in place of today's `(path, name)`. Its callers are `guest.push_secrets`, `guest.CtGuest.push_identity` and the
schema checks.

`check` refuses:

- a `source` that isn't in `secrets.sources`, the same way it refuses a recipe's `resolve:` that names an unknown
  `sources` entry;
- a `ref` that isn't one line, is longer than 1024 characters, or holds control characters;
- an `as` that breaks today's name rules (`FLAT_NAME`, not named like a directory of code, each name once).

`check` never runs a source. It doesn't look for `secrets.dir` files today either.

## The `command` contract

| | |
|---|---|
| Runs | As root on the node running pvebakery (the runner, for refreshes and builds), argv as configured with `{ref}` filled in. No shell |
| Environment | A fixed one: `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, `HOME=/root`, `LANG=C.UTF-8`, plus the source's `env`; nothing inherited. stdin is `/dev/null`, the working directory `/` |
| Success | Exit 0 with the value on stdout, taken **verbatim** (no trimming, so a trailing newline the guest's software doesn't want is the command's to leave out, as `op read --no-newline` does). Non-empty, UTF-8, at most 60 KiB, which keeps a VM's write under the guest agent's 64 KiB input limit |
| Current value | The value as the provider holds it now, never a local copy or a cache (not a CLI's local copy or an agent's cache), or a rotation is missed silently |
| Temporary failure | Exit 75 (`EX_TEMPFAIL`), or a timeout: the manager is unreachable or rate-limited. The launch or refresh fails, is retried at the next run, and is never held |
| Failure | Any other exit, empty output, output too large or not UTF-8: the ref is wrong, revoked or not readable. The launch or refresh fails; a two-slots or same-identity refresh is held, as for a failed health check |
| stderr | To the journal only: its last 3 lines, prefixed with the source's name. Never in a notification. The command must not print the value there |
| Its own credential | The command fetches it itself (from a file of its own, such as `<secrets.dir>/op-token`). pvebakery doesn't pass it in |

In practice every provider needs a wrapper: to drop a trailing newline, pick a field out of JSON, fetch its own
credential, or tell "try again" from "wrong". [secret-sources-providers.md](secret-sources-providers.md) works them
through for each provider, phase by phase. A 1Password wrapper, for example, reads its service account's token from a file and runs
`op read --no-newline`, exporting `OP_SERVICE_ACCOUNT_TOKEN` only for that call.

The token sits in the environment of a process that lives for a second. Only root can read its
`/proc/<pid>/environ`, and root can read the token file anyway. The issue's rule ("never in argv or the environment
of anything long-lived") holds: the token is never in an argv, and no long-lived process holds it.

## The built-in `file` type, for testing

A source that reads its values from a local file instead of a manager:

```yaml
secrets:
  sources:
    op:                                   # the same name the tree uses in production
      type: file
      path: /etc/pve/priv/pvebakery/test-secrets.yaml
```

```yaml
# test-secrets.yaml: ref -> value, the refs exactly as the tree writes them
"op://<vault>/<item>/password": not-a-real-password
"op://<vault>/<item>/app.env": |
  DB_HOST=db.example.com
  DB_USER=app
```

What it's for:

- **A test cluster runs the production tree unchanged.** The refs in a file source's mapping are any strings, so a
  test cluster's config can map the production source's name (`op` here) to a file. The launch templates and
  their refs stay exactly as they are in production.
- **It exercises the whole source path** with no manager and no wrapper: resolving up front, the per-run memo,
  fingerprints and rotation (edit the file, then `refresh <name>`), holds, and the `testSecrets` record.
  pvebakery's own tests use it for the same reason, alongside a stub `command` for the exit codes.
- **It's a way to try sources out** before choosing a manager.

How it behaves:

- **Read on every resolve.** The file is read at each resolve, never cached beyond the run's memo, so an edit counts
  as a rotation.
- **Strict loading.** It's loaded the way `pvebakery.yaml` is: one document, no aliases, no key twice, at most 1 MiB.
  Each value must be a string, and is held to the same 60 KiB and UTF-8 rules as a command's output.
- **Every failure is permanent.** A missing file, a missing ref, a file that's readable by group or others, or
  anything that doesn't parse fails the launch or refresh as a permanent failure, so the guest is held. Nothing
  about a file is temporary.
- **No modes check on the directory.** pvebakery doesn't check `secrets.dir`'s modes. It does refuse a file that
  others can read here, because a test file is the kind most likely to have been made carelessly.

**It warns, because it isn't for production.** A file source brings back the second copy of every credential that
sources exist to remove, and a rotation means editing a file by hand. So pvebakery says so, without failing:

- **`check`** prints one `warning:` line per source of `type: file` that the tree uses, with the templates and
  pipelines that use it. This goes through the same mechanism as `schema.memory_warnings`, so it never fails the
  check.
- **The journal** gets the warning again each time a launch or refresh resolves from a file source:
  `app: secret db-password from file source op (testing only)`.
- **The ✅ notification** for that launch or refresh ends with `secrets from file source op: testing only`. Anyone
  watching a production channel sees it at the first refresh, not just whoever runs `check`.
- **No switch silences it.** A test cluster lives with one extra line per refresh. That's deliberate: a switch to
  silence it is exactly what would get copied into a production config.

## When and where secrets are resolved

**Once per guest per run, up front.** `secretsrc.resolve(entries, log)` returns `{name: value}` for one launch
template or pipeline. Both kinds of entry go through it, so a missing `secrets.dir` file is caught at the same point.
The values are kept in memory on the guest object (`g.values`). `push_secrets` and `push_identity` read
`g.values[name]` instead of opening the file. The values are never written to disk on the node: no temp file, no
state, no log line.

Where `resolve` is called:

| Path | Where | Before |
|---|---|---|
| Launch template refresh (VM: two-slots, same-identity) | `launch.refresh`, right after the "up to date" return | The two-slots idle slot's destroy, and the same-identity swap marker and stop |
| Container launch or refresh | `containers.launch_ct`, `refresh_ct` | `create_from`, and the swap marker |
| Forced refresh on the same image | `launch.refresh`, beside `configdrift.forced_drift` | Deciding whether to swap ([Rotation](#rotation-fingerprints-and-refresh-by-name)) |
| `testSecrets` | `pipeline.build`, where the files are read today | Any instance is made (unchanged) |
| Up-to-date pass | Only for `secretRotation: auto` or `notify` | — |
| Warm pools, template VMs | Never (they take no secrets) | — |

Moving the read up front also fixes a gap that exists today. A same-identity VM reads its `secrets.dir` files in
`prepare()`, after the stop, so a missing file currently means downtime and a put-back. With the read up front, a
missing file leaves the guest running untouched.

**One call per ref per run.** A per-run memo keyed by `(source, ref)` means a credential shared by ten guests in one
`refresh_all` is fetched once. The memo is a dict on the run's log object (`RunLog`, and the build's log), dropped
when the run ends.

**No batching in v1.** One invocation per distinct ref. Most managers' CLIs read one ref per call, and the memo
already caps the calls at the number of distinct refs. See [Deferred](#deferred) for a batch protocol.

## Failure behaviour

- **The guest is left untouched.** A resolve failure is
  `BuildFailed("refresh", "secret source", "<as>: source <name>, ref <ref>: exit <n>; the journal has its stderr")`.
  It never carries the value or the command's output. Because it's raised before anything changes, the guest that ran
  before still runs.
- **Holds.** `"secret source"` joins `launch.HOLD_STEPS` only for a permanent failure. A permanent failure is held
  on its image and template, as a failed health check is today: a PR that fixes the ref ends the hold, and so does
  `pvebakery refresh <name>` after a fix in the manager. That matches the existing note in `launch.template_hash`
  ("a secret put right needs a refresh asked for by name"). A temporary failure (exit 75, or a timeout) uses step
  `"secret source unavailable"`, which isn't held: the next run tries again and alerts again.
- **No fallback to the last value.** A refresh never falls back to the value it wrote last. That would hide a
  revoked credential, and it would mean keeping values on disk. Note the one way an old value comes back by design:
  a same-identity put-back restores the old root, and the old secrets are on it.
- **`testSecrets`.** A temporary failure is a setup back-off: `"test secrets source"` joins `config.BACKOFF_STEPS`,
  so an outage posts one alert every 6 h, not one every run. A permanent failure is recorded like a missing file.
  The failure record gains `testSecretRefs: {name: "<source> <ref>"}` for the source entries, and `plan()` starts a
  build again when the pipeline's refs differ from the recorded ones. A fix in the manager alone needs
  `pvebakery run <name>`, because `plan()` never calls a source. `secrets_present` reports only the file entries.
  The dry run can't call a source: it is often run without root, and it must not hit the network.

## Rotation: fingerprints and refresh by name

Today a forced refresh of a guest already on its target image swaps only when `configdrift.forced_drift` finds
template drift. A changed secret, whether in `secrets.dir` or in a manager, is not drift, so there's no way to apply
it short of waiting for the next image.

The proposal:

- **Record.** On a successful launch or refresh, the guest's row in `guests.json` records
  `secrets: {name: fingerprint}`. This happens in the same write that records `active` and `image`, and covers file
  and source entries alike.
- **What a fingerprint is.** `HMAC-SHA256(key, "<template>\0<name>\0<value>")`, as hex. The key is 32 random bytes
  in `<secrets.dir>/.fingerprint-key`, made 0600 with `O_EXCL` on first use. Its name starts with a dot, which
  `FLAT_NAME` refuses, so no template can name it and push it into a guest.
- **Why keyed.** A plain hash of a low-entropy secret (a password) can be guessed offline by anyone who holds the
  hash. `guests.json` is root-only too, but state is what gets copied into bug reports and backups. With a key, the
  record says only "changed" or "unchanged".
- **Compare.** `refresh <name>` (force) on a guest already on its target image resolves the secrets and compares
  them with the recorded fingerprints. Names that differ, or that are missing from the record (a guest launched
  before this change, or a lost key), are a drift entry `("secrets", [names])`. `swap_drift` treats that entry like a
  field change with no config arguments: the guest is swapped onto the same image, and the summary says
  `secrets db-password changed: applied`. A two-slots guest has no downtime; a same-identity guest has its usual
  swap.
- **When it compares.** A refresh by name always compares. The daily run compares only for templates whose
  `secretRotation` asks it to ([below](#rotation-cattle-and-pets)), because comparing means calling the manager.
- **No fingerprints, no secret drift.** A template with no `secrets` records nothing and never gets secret drift.

## Rotation: cattle and pets

pvebakery's refresh strategies already split guests into cattle and pets, and rotation should follow the same split:

- **Cattle: `two-slots`.** A rotation is a rebuild with no downtime. The new slot starts with the new value and must
  pass its health check, and its `handoverCheck` if it has one, before the old slot is retired. A bad new value
  therefore never takes the service down: the new slot fails, the old one keeps running with the old value, and the
  guest is held. That makes rotation a safe rollout, so it can be automatic.
- **Pets: `same-identity`** (VMs and containers). A rotation is a swap with downtime: a stop, a new root, a start. A
  bad new value fails the health check, and the old root, with the old value, is put back: safe, but with two
  outages. A pet should be rotated deliberately, inside its window.
- **Warm pools and template VMs** take no `secrets` today, so nothing changes for them.

A launch template gets `secretRotation`:

| Value | The daily run | Default for |
|---|---|---|
| `auto` | Resolves the template's secrets and compares fingerprints. If any changed, it swaps the guest onto the same image, inside `refreshWindow` as any refresh is, and notifies `✅ app: secret db-password rotated: VM 101 runs it` | `two-slots` |
| `notify` | Resolves and compares, never swaps. If any changed, it posts one ⚠️ a day: `app: secret db-password changed in op, not applied: <hints.refresh>` | `same-identity` |
| `manual` | Never resolves. Only `refresh <name>` (or a new image) applies a rotation | — |

Notes:

- **The daily run resolves only what it needs.** It resolves only templates set to `auto` or `notify` whose guest is
  up to date, and only once per distinct ref (the memo). A template being refreshed onto a new image resolves anyway.
- **A rotation applied automatically is never held.** It's not held on the image, because the guest's image didn't
  change. Its failure is: the old slot keeps running, the guest is held as for any failed health check, and
  `refresh <name>` tries again.
- **Applying in place is deliberately left out.** Writing the new value into a running pet and running a reload
  command would avoid the downtime, but it is patching, not rebuilding. It has no safe way back either: pvebakery
  keeps no old values, so it couldn't put the old value back after a failed reload. A pet that can't afford the swap
  should become cattle (`two-slots`) for this reason alone. This could be revisited if it's asked for.

**Cattle or pet is decided at launch, not at bake time.** One image can back a `two-slots` template and a
`same-identity` one, and moving a guest between them is a template change, not a rebuild, so the image carries no
label. For operators, the guest's Proxmox notes get one more line beside `<note_prefix>-image:`:

```
pvebakery-image: img-app-1.4.0-3
pvebakery-kind: cattle (two-slots; secrets rotate: auto)
```

- **Written from the launch template** by `launch.image_note` at every launch and refresh. The up-to-date pass
  rewrites it when it differs, as it already does a missing image line, so a template change shows without a swap.
- **Display only.** pvebakery never reads the line back: the template stays the only source of truth.
- **A note, not a tag.** `Guest.ours()` requires every tag `tags()` returns, so a cattle/pet tag would turn every
  existing guest into "not ours", and so would a change of strategy. Tags also carry ownership in the threat model,
  so a label anyone with tag rights can edit has no place among them.

What pvebakery can't do for you is make old and new values overlap:

- **Rotate with overlap.** pvebakery applies a new value; it can't make the old one stay valid in the meantime.
  Between rotating in the manager and the guest's swap, the guest holds the old value. If that value was revoked at
  rotation, the service fails until the swap: for minutes with `auto`, and until someone acts with `notify` or
  `manual`.
- **The safe pattern** is a manager-side rotation with two valid values: AWS Secrets Manager's `AWSCURRENT` and
  `AWSPENDING`, a database with two users, an API with two keys. Revoke the old value only once every guest runs the
  new one. `hooks.after_secret_applied` ([below](#logging-alerting-and-audit)) tells you when that is.
- **Old values at rest.** A two-slots guest's rollback slot (stopped), and a same-identity guest's parked root disk
  or filesystem, still hold the old values until the next refresh deletes them. A rollback to either brings the old
  value back, which fails if it has been revoked. That's the right outcome, and the docs should say it's expected.

## Logging, alerting and audit

### What goes where

| Event | Journal | Notification | `metrics.jsonl` |
|---|---|---|---|
| A secret resolved | `app: secret db-password resolved (op, unchanged)` / `(…, changed)` | — | — |
| A secret resolved from a `file` source | The same, with `(testing only)` | Appended to the ✅ summary | — |
| A source's run (one line per source per run) | `secret source op: 12 refs, 0 failed, 4.1 s` | — | `{"event": "secret-source", "source", "refs", "failed", "temporary", "seconds", "at"}` |
| Temporary failure (exit 75, a timeout) | Per guest, with the command's stderr tail | **One ❌ per source per run**, not one per guest: `secret source op unavailable: app, web, db not refreshed; retried next run` | In the line above |
| A source unavailable for `warn.source_down_days` | — | A daily ⚠️, as for a build's dependency source | — |
| Permanent failure | Per guest, with the stderr tail | ❌ per guest, as today's refresh failures (held) | — |
| Rotation detected (`notify`) | Per guest | A daily ⚠️ per guest | — |
| Rotation applied (`auto`, or by name) | Per guest | ✅ per guest, naming the secrets | The existing `refresh` event, with `"secrets": [names]` |
| `check`: file sources | — | — (stderr `warning:`) | — |

Why it's shaped this way:

- **An outage affects many guests at once.** One alert per source per run says what's wrong (the manager) instead
  of burying it under one ❌ per guest. Per-guest detail stays in the journal.
- **Permanent failures are per guest,** because each one is a different ref to fix.
- **Rotations are per guest,** because each one is a swap someone may need to know about. That matters most for
  pets.

### Leak rules

These are the rules today's secret writes already follow, extended to cover sources:

- **Never logged or notified:** a value, its length, or anything derived from one. The keyed fingerprint stays in
  `guests.json` and doesn't go in the journal either: "changed" or "unchanged" says what's needed.
- **What may be logged:** the `as` name, the source name and the ref.
- **Errors** follow the rule already in `instance.write_file`: no exception text from a call that carried a value.
- **The command's stderr** goes to the journal only, never to a notification.
- **The value travels** by stdout from the command into pvebakery's memory, then by stdin to `qm guest exec
  --pass-stdin`, over the nodes' root SSH when the guest is on another node. These are the same pipes a
  `secrets.dir` file goes through today.

### Audit

- **pvebakery's side.** `guests.json` records, per guest, the fingerprints of what it was given and when (the row's
  `at`). Together with the journal, that answers "which guests have the current value of db-password, and since
  when" without storing any value. `pvebakery secrets status [<name>]` (root-only) prints that as a table: guest,
  secret, source, ref, and current, changed or unknown. With no source call (`--recorded`), it shows only what was
  recorded.
- **The manager's side.** The manager's own audit log (1Password's activity log, CloudTrail, Vault's audit device)
  shows each read, but only as the node's identity. A source's `argv` may use a `{guest}` field (the launch
  template's or pipeline's name), so a wrapper can tag its request wherever the provider records a client-supplied
  tag (Vault's request metadata, for example). The manager's log then says which guest a read was for. A source
  whose `argv` uses `{guest}` is memoised per guest and ref, not per ref, so every guest's read is its own.
- **`hooks.after_secret_applied`.** An argv, run as root after a rotation reaches a guest, with JSON on stdin as
  `notify.command` gets it: `{"guest", "secrets": [{"as", "source", "ref"}]}`, never values. This is what a
  manager-side rotation uses to learn that it may revoke the old value. A failing hook alerts and doesn't undo
  anything.


## Threat model changes

- **Assets.** A new row: "A secret source's credential (a service account token, a Vault role's secret)". Where it
  lives: wherever the source command reads it, by convention `secrets.dir`, root-only. Why it matters: it reaches
  whatever the manager account can read, and it works off the cluster too.
- **Residual risks.** A new item, "A source's token outlives the cluster":
  - Root on any node can already read every guest secret in `secrets.dir`, so a token that sees only the guests'
    secrets adds no new reader on the cluster.
  - But a stolen token goes on working elsewhere, and it gets each new value after a rotation.
  - Advise: a dedicated vault with a read-only account that sees only that vault; network restrictions on the token
    where the manager offers them; and rotating the token itself.
- **A tree author can name any ref the token reaches** and have it written into a guest they define. Today they can
  do the same with any file in `secrets.dir`, so this adds no capability. What bounds it is the token's scope; the
  tree is trusted as code (A5).
- **Providers without a machine identity are out of scope.** A password manager CLI that logs in as a user (such
  as Bitwarden's `bw`) needs a master password and a login session on each node: the credential can't be scoped
  read-only, and a runner failover breaks resolving. The docs point to the provider's machine-identity product
  instead.
- **Availability.** The manager is now a dependency of every launch and refresh that uses it, but never of a guest
  that is already running. An outage fails those launches and refreshes before any change, and they are retried at
  the next run.
- **Mitigations table.** "Secrets in an image" is unchanged. The new row: "A secret that can't be resolved breaking
  a guest. Resolved before any change; no fallback value. Code: `secretsrc.resolve`, `launch.refresh`."

## Implementation plan

Three workstreams: **A**, the code in pvebakery itself, mostly in order; **B**, the reference wrappers, which run in
parallel once A2 has fixed the contract; and **C**, the docs, which move with each PR. Each PR is one change with its
tests and its part of the docs, as CONTRIBUTING.md asks. Sizes are rough: S under ~200 lines, M under ~600, L more.

```mermaid
flowchart LR
  A1["A1 resolve up front<br/>(files only)"] --> A2["A2 sources"]
  A1 --> A4["A4 fingerprints,<br/>rotation by name"]
  A2 --> A3["A3 secret-source test"]
  A2 --> A6["A6 testSecrets sources"]
  A2 --> A5["A5 rotation modes,<br/>alerting, notes"]
  A4 --> A5
  A3 --> B1["B1 1Password, AWS"]
  B1 --> V["live validation"]
  A5 --> V
  A6 --> V
  V --> R["release: phase 1"]
  R --> B2["B2 Vault, OpenBao"] --> B3["B3 Azure"] --> B4["B4 SOPS, GCP, others"]
```

### Workstream A: pvebakery

| PR | What | Depends on | Size |
|---|---|---|---|
| **A1. Resolve up front, files only** | `secretsrc.resolve` for today's two entry forms (a name and `{from, as}`). `guest.push_secrets` and `push_identity` read `g.values`, and `launch.refresh`, `containers.launch_ct` and `refresh_ct` call `resolve` before anything changes. No new config and no new tree keys. | — | S |
| **A2. Sources** | `secrets.sources` (the `command` and `file` types, and `env`). The `{source, ref, as}` form and its checks. The command runner: the fixed environment, `{ref}` and `{guest}`, the stdout cap, the timeout, and the exit-75 split. The per-run memo, the hold steps, one ❌ per source per run, the `file` type's warnings, and the source line in `metrics.jsonl`. | A1 | L |
| **A3. `pvebakery secret-source test`** | The contract check, run as a resolve would, reporting everything but the value. | A2 | S |
| **A4. Fingerprints and rotation by name** | `guests.json`'s `secrets` record, `.fingerprint-key`, secret drift in `forced_drift` and `swap_drift`, and `pvebakery secrets status`. It works for `secrets.dir` files alone, so it can be built alongside A2. | A1 | M |
| **A5. Rotation modes and alerting** | `secretRotation` and its defaults per strategy in the daily run, `hooks.after_secret_applied`, the daily ⚠️s, the source-down warning, and the `<note_prefix>-kind:` line. | A2, A4 | M |
| **A6. `testSecrets` sources** | The source form in `pipeline.build`, `testSecretRefs` in the failure record and `schema.check_state`, `plan()`, and the back-off step. It can be built alongside A4 and A5. | A2 | M |

Why the work is cut this way:

- **A1 goes first and alone** because it's the riskiest code. It moves a read into the refresh paths' most careful
  part: before the swap marker, the stop, and the idle slot's destroy. It's a fix on its own merits, since a missing
  `secrets.dir` file no longer causes downtime, and it adds no new feature, so its review can focus on the
  ordering. Its tests: a missing file leaves each strategy's guest untouched (two-slots, same-identity VM,
  same-identity CT, and a first launch), and the rest of the refresh suite passes unchanged.
- **A2 is the one large PR.** The config, the tree form and the runner only make sense together, and splitting them
  would merge config keys that do nothing. Its tests use a stub source (prints, fails, exits 75, hangs, prints too
  much) and the `file` type. A known value is grepped for in the captured journal, the Slack stub and
  `metrics.jsonl`, and must appear in none. One outage across three guests makes one ❌.
- **A4 alongside A2** keeps the two largest pieces of design independent. Fingerprints don't care where a value
  came from.
- **A5 last in A** because it's the only part that adds behaviour to the daily run.

### Workstream B: reference wrappers

Each B PR is wrappers in `examples/secret-sources/`, a stub of each CLI in `tests/fixtures`, tests (success, a JSON
field, not found, throttled, a hang, oversized output, and a newline left in), and that provider's section moved
from secret-sources-providers.md into the docs. They change no pvebakery code, so they can be reviewed quickly and
in any order once their dependencies are in.

| PR | What | Depends on |
|---|---|---|
| **B1** | 1Password, AWS Secrets Manager, AWS Parameter Store | A3 (each wrapper's tests run it through `secret-source test`) |
| **B2** | HashiCorp Vault and OpenBao, and settling how `{guest}` reaches Vault's audit log | B1's layout |
| **B3** | Azure Key Vault and App Configuration | B1's layout |
| **B4** | SOPS with age, Google Cloud Secret Manager, Bitwarden Secrets Manager, and the docs list of the rest | B1's layout |

B2 to B4 are phases 2 to 4. They follow B1 for its layout and test harness, not because of code they need.

### Workstream C: docs

- Each A and B PR moves its own part into config.md, tree.md, design.md and threat-model.md. The threat model rows
  land with A2; the upgrade notes land with the PR whose behaviour they describe.
- The proposal files are deleted by the PR that finishes phase 1. A pointer to #32 and this design's PR in
  design.md keeps the reasoning findable.

### Validation and release

Phase 1 ships as one release, once A1 to A6 and B1 are in. A1 may go out earlier in a patch release, since it's a
fix with nothing new to configure.

Before that release, run it on a real cluster, since the tests use `stubpve` and stub CLIs. Use a test cluster with
one real provider (1Password or AWS) and the `file` type, and check that:

- [ ] A two-slots VM, a same-identity VM and a same-identity CT launch with sourced secrets.
- [ ] Rotating a secret in the manager and running `refresh <name>` swaps each guest. Running it again with nothing
      changed does nothing.
- [ ] `auto` swaps a two-slots guest at the next daily run, inside its window. `notify` warns a pet and doesn't
      swap.
- [ ] Blocking the manager's host fails the run before any change, makes one ❌, and recovers the run after it's
      unblocked.
- [ ] Revoking a ref holds the guest, and `refresh <name>` after fixing it ends the hold.
- [ ] `secret-source test` passes on every node that can be the runner, and fails cleanly on one without the CLI.
- [ ] No value appears in the journal, Slack or `metrics.jsonl` (grep for a known one).

Upgrade notes for that release:

- **A1:** a missing `secrets.dir` file now fails before a guest is touched.
- **A4:**
  - A refresh by name now applies a changed `secrets.dir` file.
  - A guest launched before the upgrade has no fingerprint record, so its first refresh by name swaps it once.
- **A5:**
  - `two-slots` guests default to `secretRotation: auto`, which includes `secrets.dir` files. A changed file is now
    applied by the daily run, inside the window. Set `manual` to keep today's behaviour.
  - Same-identity guests default to `notify`, and will warn daily about a changed file.

## Deferred

- **Built-in types.** For example `type: onepassword` with a `token_file`, calling the 1Password Connect or service
  account API through `urllib`. It would save the wrapper script but tie pvebakery to one vendor's API. It's worth it
  only if the wrapper turns out to be a common stumbling block.
- **A batch protocol.** `type: command` with `batch: true`: the refs as a JSON list on stdin, and `{ref: value}` as
  JSON on stdout. This is for managers with a bulk read and tight rate limits. The per-run memo may make it
  unnecessary.
- **Recipes declaring the secrets their image expects,** so `check` catches a launch template that doesn't supply
  them: #40.
- **Applying a rotation in place to a pet**, with a reload command. See
  [Rotation: cattle and pets](#rotation-cattle-and-pets) for why not.

## Decisions

1. **A permanent resolve failure is held,** like a failed health check. After a fix in the manager, `refresh <name>`
   ends the hold.
2. **A guest with no fingerprint record counts as changed** on a forced refresh, so each such guest swaps once.
3. **The value is taken verbatim.** Wrappers leave out the trailing newline, and `secret-source test` warns when one
   is there.
4. **`testSecrets` doesn't get the `{from, as}` form for now.** It can be added if someone asks.

## Changes from testing against providers

[secret-sources-providers.md](secret-sources-providers.md) checks the `command` pattern against 1Password, AWS
Secrets Manager and Parameter Store (phase 1), Vault and OpenBao (phase 2), Azure Key Vault and App Configuration
(phase 3), and SOPS, Google Cloud Secret Manager and Bitwarden Secrets Manager (phase 4). The pattern holds for all of them. These are the changes the check led to, already made above:

- **Wrappers are the normal case, not one line of config.** pvebakery ships tested reference wrappers and a contract
  check (`pvebakery secret-source test`), which is also how a new provider is accepted.
- **Sources get an optional `env`** of non-secret variables (config paths, a proxy), because the fixed environment
  was too strict.
- **The contract requires the current value**, never a cache.
- **Refs that pick a field out of JSON** use one convention: `<native id>[#<field>]`.
- **The cost of a wrong exit code.** No provider's CLI separates throttling from not-found by exit code, so the
  wrapper decides from stderr. A wrong decision is safe either way: a temporary failure misread as permanent puts the
  guest on hold until `refresh <name>`, and a permanent one misread as temporary alerts every run until it's fixed.
  Neither changes a guest or uses a stale value.
- **Every node that can be the runner** needs the provider's CLI. The docs say so, and
  `secret-source test` checks it.
- **A provider needs a machine identity.** CLIs that log in as a user, with a session kept on one node (such as
  Bitwarden's `bw`), are out of scope.
