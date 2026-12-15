# Design: secret sources (issue 32)

Status: merged as the design, revised after an independent review against the code. Implemented so far: A1 (secrets read
up front, `secretsrc.read_secrets`), A2 (sources), A3 (`pvebakery secret-source test`), A4 (fingerprints, rotation by
name and `pvebakery secrets status`), A5 (rotation modes: `secretRotation`, the scheduled check and the baseline
rule's scheduled half, `secretprints.rotation_check`), A6 (`testSecrets` sources, `secretsrc.read_testsecrets`, and
the refs sidecar) and B1 (the 1Password and AWS wrappers, [secret-sources.md](../secret-sources.md)); the rest (B2 to
B4 and the release) isn't yet. Each part's user-facing docs move into
[config.md](../config.md), [tree.md](../tree.md), [design.md](../design.md) and [threat-model.md](../threat-model.md)
as it's implemented, and this page goes once the last is in.

## Summary

- **The new entry.** A launch template's `secrets` entry (and a pipeline's `testSecrets` entry) can name a **secret
  source** and a **ref** instead of a file in `secrets.dir`.
- **The source.** It's set up once in the site config as a `command`: an argv run as root on the runner, with the
  ref as an argument, that prints the value on stdout.
- **When.** pvebakery resolves each of a guest's secrets **once per launch or refresh, before anything about the
  guest changes**, then writes it into the guest exactly as a `secrets.dir` file is written today. Nothing changes
  on the guest side.

Rotation:

- **pvebakery records a keyed fingerprint** of each secret it wrote into a guest.
- **A refresh by name re-checks.** `pvebakery refresh <name>` on a guest already on its target image resolves the
  secrets again. A secret that changed, or one the template no longer lists, makes it swap the guest onto the same
  image: rebuild, don't patch.
- **The scheduled refresh run checks at most once a day per guest,** and only where the template's
  `secretRotation` asks for it: `auto` for cattle, `notify` for pets.

What it takes:

- **Site config:** `secrets.sources`, next to the existing `secrets.dir`.
- **Tree:** one new entry form, `{source, ref, as}`.
- **Code:**
  - a new module, `secretsrc`;
  - changes in `config`, `schema`, `guest`, `launch`, `containers`, `configdrift`, `pipeline`, `dryrun`,
    `schedule` and `cli`.
- **Not added:** no manager API client, and nothing from pip. Each provider is a small wrapper script; the reference
  ones are in [examples/secret-sources/](../../examples/secret-sources/), set up as
  [secret-sources.md](../secret-sources.md) says, and the later phases' in
  [secret-sources-providers.md](secret-sources-providers.md).

## Goals and non-goals

Goals:

- **One copy of each credential: the manager's.** `secrets.dir` stays, for what pvebakery itself writes (host keys,
  read-back keys) and for sites that don't use a manager.
- **A refresh brings a guest's secrets to the manager's current values.** A rotated credential is applied by
  `pvebakery refresh <name>`, or by the scheduled run for templates that ask for it, with no copy by hand.
- **Guests never hold a manager token,** and never need a manager CLI in their image.
- **A secret that can't be resolved fails the launch or refresh before the guest changes.**

Non-goals, for now:

- **Applying a rotation in place to a running guest.** See [Rotation: cattle and pets](#rotation-cattle-and-pets).
- **A built-in client for any manager** (such as `type: onepassword`). See [Deferred](#deferred).
- **Sources for `hostKey`, `readBack` or `files[].from`.** pvebakery writes these itself, or they are public keys,
  so they stay in `secrets.dir`.
- **Changing anything inside the guest.** The path (`<config_dir>/secrets/<name>`), the owner (root) and the modes
  (the directory 0700, each file 0600) stay as they are.

## Site config, the entry form, the contract and the `file` type (done in A2)

Now in the docs:
- **`secrets.sources`,** its `command` and `file` types, `env`'s checks, a source's credential outside `secrets.dir`,
  the command contract and the cap: [config.md](../config.md#secretssources).
- **The `{source, ref, as}` entry** and its checks: [tree.md](../tree.md#launch-templates).
- **Where secrets are read:** [design.md](../design.md#launch-templates-and-guests). Each path reads them just before
  its own first change to the guest: the two-slots path in `launch.refresh`, a same-identity VM's in
  `launch.refresh`, and a container's in `containers.launch_ct` and `refresh_ct`. The rows below for refresh by name,
  the scheduled check and `testSecrets` came with A4, A5 and A6: [config.md](../config.md#secret-rotation) and
  [tree.md](../tree.md#pipelines).

| Path | Resolved | Before |
|---|---|---|
| A refresh by name on the same image (A4) | Beside `configdrift.forced_drift` | Deciding whether to swap ([Rotation](#rotation-fingerprints-and-refresh-by-name)) |
| The scheduled run's check of an up-to-date guest (A5) | Only for `secretRotation: auto` or `notify`, at most once a day per guest, after the up-to-date pass's own work (HA, notes, `sync_files`, the runner's registration) | Deciding whether to swap or warn. A failure here never skips that other work |
| `testSecrets` (A6) | In `pipeline.build`, where the files are read today | Any instance is made (as today) |

**What A2 does on a failure,** for A6 to match: a temporary failure (exit 75, a timeout, or a source skipped as down
for the rest of the run) posts one ⚠️ a day per source keyed `secret-source:<name>`, naming the guests blocked, from
`secretsrc.report_sources` at the run's end; a permanent one posts one ⚠️ a day per guest keyed `secret:<guest>`, from
`launch.refresh_one`. Neither is a ❌ or a hold. A `secrets.dir` file that can't be read stays a ❌, as in A1.

**`testSecrets` (A6):**
- **A temporary failure** is a setup back-off: `"test secrets source"` joins `config.BACKOFF_STEPS`.
- **A permanent failure** is recorded like a missing file, but the source entries' refs go in a **sidecar file**
  beside `backoff.json`, not in `state.json`'s failure record. `check_state` uses strict keys, so a new key there
  would stop an older pvebakery from reading the state after a rollback.
- **`plan()` retries** when the pipeline's refs differ from the sidecar's.
- **What reports which entries.** `secrets_present` and `record_failure`'s `testSecrets` map cover file entries
  only. Today `record_failure` iterates every entry (`pipeline.py:647`).
- **A fix in the manager alone needs `pvebakery run <name>`,** because neither `plan()` nor the dry run ever calls
  a source.

## Rotation: fingerprints and refresh by name

Today, a refresh by name of a guest already on its target image swaps only when `configdrift.forced_drift` finds
template drift. A changed secret isn't drift, so there's no way to apply it short of the next image.

- **Record.**
  - On a successful launch or refresh, the guest's row in `guests.json` records
    `secrets: {name: fingerprint}` and `secrets_key: <key id>`, in the same write that records `active` and
    `image`. File and source entries alike are recorded.
  - If the cluster filesystem is read-only (no quorum), the record isn't written. The refresh succeeds, and the next
    one records it.
- **What a fingerprint is.**
  - `HMAC-SHA256(key, "<template>\0<name>\0<value>")`, as hex.
  - The key is 32 random bytes in `/etc/pve/priv/pvebakery/sources/.fingerprint-key`, made 0600 with `O_EXCL` on
    first use. Without quorum it can't be made, and fingerprints simply aren't recorded yet.
  - The key id is `HMAC(key, "pvebakery fingerprint key")[:16]`, so a lost or replaced key is recognised as such.
- **Why keyed.** `guests.json` gets pasted into bug reports. A plain hash of a low-entropy secret could then be
  guessed offline, and a keyed one can't. This doesn't protect a backup of the whole cluster filesystem, which holds
  the key too.
- **Secret drift is its own value, not an entry in the template-drift list:**
  - **What it is.** `secret_drift(lt, cur, values)` returns the names whose fingerprint differs, plus names recorded
    but no longer in the template (a removed or renamed secret, whose file would otherwise stay in the guest).
  - **How the swap uses it.** `launch.refresh` passes it alongside the config drift. `swap_drift` gets a
    `secrets_changed` flag. With it set and no config drift, it returns "swap with no config fields" rather than
    None. Today `swap_drift` would return None (`configdrift.py:173-176`) and the swap would be silently skipped.
  - **The summaries** format it separately (`secrets db-password changed: applied`). `drift_text` and its
    three-field entries are untouched.
  - **Running and owned.** A guest that isn't ours, or isn't running, isn't swapped for secret drift, as for config
    drift.
- **No record, or a different key:**
  - **On a refresh by name,** it counts as changed, so the guest swaps once (decision 2).
  - **On the scheduled check,** a baseline is recorded instead. There's no swap and no warning, only one
    notification listing the guests baselined, since a baseline can't prove the guest has those values:
    `fingerprints recorded for app, web: refresh them by name to be sure they match`.

    This is what makes the upgrade quiet, and what makes a lost key a single notice rather than a mass swap.
- **No secrets, no record.** A template with no `secrets` records nothing and never has secret drift.

## Rotation: cattle and pets

pvebakery's refresh strategies already split guests into cattle and pets:

- **Cattle: `two-slots`.** A rotation is a rebuild with no downtime. The new slot starts with the new value and must
  pass its health check, and its `handoverCheck` if it has one, before the old slot is retired. A bad new value
  never takes the service down: the new slot fails, and the old one keeps running.
- **Pets: `same-identity`** (VMs and containers). A rotation is a swap with downtime. A bad new value fails the
  health check, and the old root, with the old value, is put back: safe, but with two outages. A pet should be
  rotated deliberately.
- **Warm pools and template VMs** take no `secrets`.

A launch template gets `secretRotation`:

| Value | The scheduled refresh run | Default for |
|---|---|---|
| `auto` | Checks at most once a day. If a secret changed, it swaps the guest onto the same image, inside `refreshWindow`, and notifies `✅ app refreshed: … secret db-password changed: rotated (secretRotation auto)` | `two-slots` |
| `notify` | Checks at most once a day, never swaps. If a secret changed, one ⚠️ a day: ``guest app: secret db-password changed in op, not applied: `<hints.refresh>` applies it (a swap onto the same image)`` | `same-identity` |
| `manual` | Never checks. Only `refresh <name>`, or a new image, applies a rotation | — |

**At most once a day:**
- **Recorded per guest.** Each guest's row records when it was last checked (`secrets_checked`). The check is
  skipped if that was under 20 hours ago.
- **Not in build runs.** Refreshes started by a build (`pipeline.py:809`) never run the rotation check, only the
  refresh they were started for.

**A failed rotation isn't retried with the same values.**
- **Why the existing hold can't do it.** Holds don't work for a swap onto the same image: `held()` ignores any hold
  whose image `guests.json` already records (`launch.py:718-720`).
- **What's recorded instead.** A rotation that fails (the new slot or root fails its checks) records the digest of
  the fingerprints it tried in the guest's `holds.json` entry, as `rotation: <digest>`. The rotation check skips the
  guest while the resolved values have the same digest, and posts one ⚠️ a day. Changed values, a new image, or
  `refresh <name>` try again.
- **The ❌ text.** `refresh_one` counts a rotation swap as "same image", so it never calls `set_hold`, and its ❌
  doesn't wrongly say "Held". Today it computes `same` only for a forced refresh (`launch.py:815-816`).

What a rotation costs, beyond the swap itself:

- **Two-slots:**
  - the swap destroys the idle slot, which was the rollback to the previous image. After a rotation, the rollback is
    the same image with the old values;
  - with `readBack`, the swap runs the handover and `hooks.after_readback`, as any refresh does.
- **Same-identity:** the swap drops the older root disks it had kept, as any refresh does.

**Applying in place is left out.** Writing the new value into a running pet and running a reload command would
avoid the downtime, but it is patching, not rebuilding. And pvebakery keeps no old values, so there is no way back
from a failed reload. A pet that can't afford the swap should become cattle.

**Cattle or pet is decided at launch, not at bake time.** One image can back a `two-slots` template and a
`same-identity` one, and changing between them is a template change, so the image carries no label. A display-only
line in the guest's notes is [deferred](#deferred).

**Make the old and new values overlap.** pvebakery applies a new value; it can't keep the old one valid in the
meantime. Between rotating in the manager and the guest's swap, the guest holds the old value. If rotating revoked
it, the service fails until the swap: for up to a day with `auto`, longer with `notify` or `manual`. The safe pattern
is a rotation with two valid values (AWS Secrets Manager's `AWSCURRENT` and `AWSPENDING`, two database users, two API
keys), revoking the old one only once `pvebakery secrets status` shows every guest on the new one.

**Old values at rest.** A two-slots guest's stopped rollback slot, and a same-identity guest's parked root, hold the
old values until the next refresh deletes them. A rollback to either brings the old value back, which fails if it
has been revoked. That is expected, and the docs should say so.

## Logging, alerting and audit

### What goes where

| Event | Journal | Notification | `metrics.jsonl` |
|---|---|---|---|
| A secret resolved | `app: secret db-password resolved (op, unchanged)` / `(…, changed)` | — | — |
| From a `file` source | The same, with `(testing only)` | Appended to the ✅ | — |
| A source's run (one line per source per run) | `secret source op: 12 refs, 0 failed, 4.1 s` | — | `{"event": "secret-source", "source", "refs", "failed", "temporary", "seconds", "at"}` |
| Temporary failure (exit 75, a timeout, or the source skipped as down) | Per guest, with the stderr tail | ⚠️ once a day per source, naming the guests blocked | In the line above |
| Permanent failure | Per guest, with the stderr tail | ⚠️ once a day per guest | In the line above |
| Rotation detected (`notify`) | Per guest | ⚠️ once a day per guest | — |
| Rotation applied (`auto`, or by name) | Per guest | ✅ per guest, naming the secrets | The existing `refresh` event, with `"secrets": [names]` |
| A rotation that failed | Per guest | ⚠️ once a day per guest while the same values fail | — |
| Fingerprints baselined | Per guest | One info notice per run that baselined any | — |
| `check`: file sources | — | stderr `warning:` | — |

Why it's shaped this way:

- **Nothing about a secret is a ❌ on its own.** Each failure above changes nothing and is retried. A once-a-day ⚠️
  per source or per guest is enough to act on, and a ❌ on every run would be noise. Failures after the swap starts
  (health check, handover) are ❌ as today.
- **An outage is one alert per source,** not one per guest.

### Leak rules

These are the rules today's secret writes already follow, extended to cover sources:

- **Never logged, notified or recorded:**
  - a value, or its length;
  - an exception's text from anything that handled a value.

  The fingerprints stay in `guests.json`; the journal only ever says "changed" or "unchanged".
- **What may be logged:** the `as` name, the source's name and the ref.
- **The command's stderr goes to the journal only.** Its readers are root and the `adm` and `systemd-journal`
  groups.
- **The value's path.** It travels by stdout from the command into pvebakery's memory, then by stdin to
  `qm guest exec --pass-stdin`, over the nodes' root SSH when the guest is on another node. These are the same pipes
  a `secrets.dir` file goes through today.

### Audit

- **pvebakery's side.**
  - **What's recorded.** `guests.json` records each guest's fingerprints, its key id and when it was last refreshed.
  - **What you can read back.** `pvebakery secrets status [<name>]`, root-only, prints guest, secret, source, ref,
    and whether the guest has the current value (`current`, `changed` or `unknown`). With `--recorded` it shows only
    what was recorded, without calling a source.
  - **What it's for.** This is how to know when every guest has the new value, so the old one can be revoked.
- **The manager's side.**
  - **What it logs.** The manager's own audit log (1Password's activity log, CloudTrail, Vault's audit device) shows
    each read as the node's identity.
  - **Naming the guest.** A source whose `argv` uses `{guest}` lets its wrapper tag a request wherever the provider
    records a client-supplied tag. The manager's log then names the guest.

## Threat model changes (done in A2)

Now in [threat-model.md](../threat-model.md): the asset row for a source's credential, the residual risks (a token
that outlives the cluster, a tree author naming any ref, `env`'s checks, availability) and the mitigation rows.

## Implementation plan

Three workstreams:
- **A, the code in pvebakery itself,** mostly in order;
- **B, the reference wrappers,** which run in parallel once A3 is in;
- **C, the docs,** which move with each PR.

Each PR is one change with its tests and its part of the docs. Sizes are rough: S under ~200 lines, M under ~600,
L more.

```mermaid
flowchart LR
  A1["A1 resolve up front<br/>(files only)"] --> A2["A2 sources"]
  A1 --> A4["A4 fingerprints,<br/>rotation by name"]
  A2 --> A3["A3 secret-source test"]
  A2 --> A6["A6 testSecrets sources"]
  A2 --> A5["A5 rotation modes"]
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
| **A1. Resolve up front, files only** | `secretsrc.read_secrets` for today's two entry forms, called once in `launch.refresh` and passed to the guest and to `launch_ct` and `refresh_ct`. `push_secrets` and `push_identity` read `g.values`. No new config, no new tree keys, no cap on file values | — | M |
| **A2. Sources** | `secrets.sources` (`command`, `file`, `env`), the `{source, ref, as}` form and its checks, including refs starting with `-` and credentials in `secrets.dir`. The runner (a new session, killing the whole process group, strict UTF-8, the cap, one-pass fields), the memo, skipping a source that's down, the sanitised errors, the daily ⚠️s, the `file` warnings and the metrics line | A1 | L |
| **A3. `pvebakery secret-source test`** | Runs a source as a resolve would, reporting everything but the value | A2 | S |
| **A4. Fingerprints and rotation by name** | The `guests.json` record and key id, the key file, `secret_drift` (including removed names) and its path through `swap_drift` and both swap paths, the separate summary text, the baseline rule, and `pvebakery secrets status` | A1 | M |
| **A5. Rotation modes** | `secretRotation` and its defaults, the once-a-day check (after the up-to-date pass, and never in build runs), the `rotation` digest in `holds.json`, and `refresh_one`'s `same` for rotation swaps | A2, A4 | M |
| **A6. `testSecrets` sources** | The source form in `pipeline.build`, the sidecar of refs, `plan()`, `record_failure` and `secrets_present` covering file entries only, and the back-off step | A2 | M |

Why the work is cut this way:

- **A1 goes first and alone** because it's the riskiest code: it moves a read ahead of the swap marker, the stop and
  the idle slot's destroy, in three paths. It's a fix on its own, so its review can focus on the ordering. Its
  tests: a missing file leaves each strategy's guest untouched (two-slots, same-identity VM, same-identity CT, a
  first launch), and the rest of the refresh suite passes unchanged.
- **A2 is the one large PR.** The config, the tree form and the runner only make sense together.
- **A4 is built alongside A2.** Fingerprints don't care where a value came from. A4 isn't released on its own; see
  below.
- **A5 is last in A,** because it's the only part that adds behaviour to scheduled runs.

Tests beyond each PR's obvious ones:

- **A2:**
  - a stub source that prints, fails, exits 75, hangs, hangs in a grandchild (the process-group kill), prints too
    much, or prints bytes that aren't UTF-8;
  - a malformed `file` source;
  - 40 refs behind a source that's down, finishing in one timeout;
  - a ref starting with `-`, refused;
  - a source credential in `secrets.dir`, refused;
  - **a leak grep:** a known value searched for in the captured journal, the Slack stub, `metrics.jsonl`, the run
    directory's logs, `state.json`, `backoff.json`, `holds.json`, `guests.json`, `daily.json` and the sidecar, and in
    the output of a source that raises in an unexpected way. It must appear in none.
- **A4:**
  - a refresh by name with a changed value swaps, with an unchanged value doesn't, with a removed secret swaps, and
    with no record swaps once;
  - the summary text with secret drift only;
  - a changed key id.
- **A5:**
  - an upgrade (rows without records) under the defaults: baselines, no swap, one notice;
  - `auto` swaps inside the window and not outside it;
  - a failing `auto` rotation isn't retried with the same values, and is retried with new ones;
  - `notify` warns once a day;
  - `manual` never calls a source;
  - a build run never checks;
  - a resolve failure in the check doesn't skip `sync_files`, HA or the runner's registration.

### Workstream B: reference wrappers

Each B PR contains:
- wrappers in `examples/secret-sources/`: shell (`.sh`, for shellcheck) where they can be, Python where they parse
  JSON;
- a stub of each CLI in `tests/fixtures`;
- tests: success, a JSON field, not found, throttled, a hang, too much output, a newline left in;
- that provider's section moved into the docs.

They change no pvebakery code.

| PR | What | Depends on |
|---|---|---|
| **B1** | 1Password, AWS Secrets Manager, AWS Parameter Store | A3 |
| **B2** | HashiCorp Vault and OpenBao, settling how `{guest}` reaches Vault's audit log | B1's layout |
| **B3** | Azure Key Vault and App Configuration | B1's layout |
| **B4** | SOPS with age, Google Cloud Secret Manager, Bitwarden Secrets Manager, and the docs list of the rest | B1's layout |

### Workstream C: docs

- **With each PR.** Each A and B PR moves its own part into config.md, tree.md, design.md and threat-model.md. The
  threat model rows land with A2, and the upgrade notes with the PR they describe.
- **At the end of phase 1.** The PR that finishes it deletes the proposal files and leaves a pointer to [issue 32](https://github.com/sethkor/pvebakery/issues/32) in
  design.md.

### Validation and release

Phase 1 ships as one release, once A1 to A6 and B1 are in. A1 can go out earlier in a patch release, since it's a
fix with nothing to configure. A4 doesn't ship before A5: it's the baseline rule that makes the upgrade quiet.

Before that release, run it on a real cluster with one real provider and the `file` type:

- [ ] A two-slots VM, a same-identity VM and a same-identity CT launch with sourced secrets.
- [ ] A value with non-ASCII text, and one near the cap, reach a VM intact. Settle whether `--pass-stdin` needs the
      cap at all.
- [ ] Rotate in the manager, then `refresh <name>`: each guest swaps. Again with nothing changed: nothing happens.
- [ ] A rotation to a value that fails the health check: the two-slots guest keeps its old slot; the same-identity
      guest is put back with the old value; neither is retried until the value changes.
- [ ] A two-slots guest with `readBack` rotates, with its handover.
- [ ] `auto` swaps at the next scheduled run, inside the window. `notify` warns once a day.
- [ ] Upgrade with existing guests: baselines and one notice, with no swaps.
- [ ] Block the manager's host: the run fails before any change, takes one timeout per source rather than one per
      ref, posts one ⚠️, and recovers once the host is unblocked. Do it again during a build-triggered refresh.
- [ ] Move the runner to another node, then refresh: the sources work there, and `secret-source test` passes on
      every node that can be the runner.
- [ ] No value anywhere: grep the journal, Slack, `metrics.jsonl`, the run logs and the state files for a known one.

Upgrade notes for that release:

- **A1:** a missing `secrets.dir` file now fails before a guest is touched.
- **A4:**
  - A refresh by name now applies a changed or removed `secrets.dir` file.
  - A guest with no fingerprint record swaps once on its first refresh by name.
- **A5:**
  - `two-slots` guests default to `secretRotation: auto`, and `same-identity` to `notify`. This includes plain
    `secrets.dir` files: a changed file is applied, or warned about, by the scheduled run. Set `manual` to keep
    today's behaviour.
  - The first scheduled run records baselines for existing guests, with one notice and no swaps. Refresh by name any
    guest whose secrets may have changed before the upgrade.

## Deferred

- **Built-in types,** such as `type: onepassword` through `urllib`. It would save a wrapper, but tie pvebakery to
  one vendor's API.
- **A batch protocol:** refs as JSON on stdin, `{ref: value}` on stdout. The memo may make it unnecessary.
- **A display-only cattle/pet line in guests' notes** (`<note_prefix>-kind:`). When it's added, its rewrite must
  keep a container's `<note_prefix>-rollback:` line. Today the up-to-date pass passes `rb=None` once a rollback line
  exists (`launch.py:245-250`), and `set_note` replaces the whole description.
- **`hooks.after_secret_applied`,** to tell a manager-side rotation when it may revoke the old value. As designed, it
  couldn't say *which* value a guest got, so automation built on it would race a second rotation.
  `secrets status` covers the need for now.
- **Recipes declaring the secrets their image expects:** [issue 40](https://github.com/sethkor/pvebakery/issues/40).
- **Applying a rotation in place to a pet.** See [Rotation: cattle and pets](#rotation-cattle-and-pets).

## Decisions

1. **Resolve failures are never held.** They change nothing; they're retried each run and alerted once a day per
   source or per guest. (This changes the earlier decision to hold them: holds don't work for same-image swaps, and
   a hold only blocked recovery.)
2. **No fingerprint record:** a refresh by name swaps once; the scheduled check records a baseline quietly.
3. **The value is taken verbatim.** Wrappers leave out the trailing newline, and `secret-source test` warns about
   one.
4. **`testSecrets` doesn't get the `{from, as}` form** for now.
5. **The cattle/pet notes line and the after-applied hook are deferred** out of phase 1.
6. **Source credentials live outside `secrets.dir`,** and `check` enforces it.

## Changes from testing against providers

[secret-sources-providers.md](secret-sources-providers.md) checks the pattern against 1Password and AWS Secrets
Manager and Parameter Store (phase 1), Vault and OpenBao (phase 2), Azure Key Vault and App Configuration (phase 3),
and SOPS, Google Cloud Secret Manager and Bitwarden Secrets Manager (phase 4). It holds for all of them. These are
the changes that check led to, already made above:

- **Wrappers are the normal case.** pvebakery ships tested reference wrappers and a contract check,
  `pvebakery secret-source test`.
- **Sources get an optional `env`,** because the fixed environment was too strict.
- **The contract requires the current value,** never a cache.
- **JSON refs share one convention:** `<native id>[#<field>]`.
- **Wrappers judge "try again" from stderr,** because no provider's CLI separates throttling from "not found" by
  exit code. A wrong judgment leaves the guest untouched and is retried, but a false "try again" also skips the
  source's other refs for that run, so wrappers count only a clear sign.
- **The CLI must be on every node that can be the runner,** and `secret-source test` checks it.
- **A provider needs a machine identity.**

## Review

An independent review checked this design against the code. It found the problems the revision above fixes:

- holds don't work for a swap onto the same image;
- secret-only drift was silently dropped by `swap_drift`;
- the upgrade would have swapped or warned about every guest;
- "daily" was really several runs a day;
- a source's token could be pushed into a guest;
- exception text could leak a value to Slack and metrics;
- `run_capped`'s decoding and timeout kill didn't fit the contract;
- a state key that broke rolling back;
- the notes rewrite that wiped a container's rollback line;
- a removed secret that never counted as drift;
- a source that's down holding the run for one timeout per ref;
- option injection through a ref starting with `-`.
