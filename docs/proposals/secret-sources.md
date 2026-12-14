# Design: secret sources (issue 32)

Status: merged as the design, revised after an independent review against the code. Implemented so far: A1 (secrets read
up front, `secretsrc.read_secrets`); the rest isn't yet. Once it is, the user-facing parts move into
[config.md](../config.md), [tree.md](../tree.md), [design.md](../design.md) and [threat-model.md](../threat-model.md),
and this page goes.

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
  ones are in [secret-sources-providers.md](secret-sources-providers.md).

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

## Site config: `secrets.sources`

The sources go under the existing `secrets` key, so everything about secrets is in one place:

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
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}   # optional, non-secret
```

- **Checked like the other keys.** `config.CONFIG` gains `"secrets.sources": ({}, "secret_sources")`, checked in
  `_cfg_secret_sources` the same way `_cfg_sources` checks `sources`: strict keys, a name matching `config.NAME`,
  and a `type` from `SECRET_SOURCE_TYPES`. The type is `command`, or `file` for testing
  ([below](#the-built-in-file-type-for-testing)).
- **`argv` follows the `hooks.*` rules.** It uses the existing `argv` check: an absolute path first, one-line
  strings, and two fields:
  - `{ref}`, which must appear at least once and as a whole argument, so a ref is never split or pasted into
    another word;
  - `{guest}`, the launch template's or pipeline's name, for the manager's audit log.

  Fields are substituted in one pass over each argument, so a ref that happens to contain the text `{guest}` stays
  literal.
- **`env` is optional:** non-secret variables added to the fixed environment, such as config paths
  (`AWS_CONFIG_FILE`, `AZURE_CONFIG_DIR`, `VAULT_ADDR`) and a proxy (`HTTPS_PROXY`). It is a guard against mistakes,
  not a security boundary: the config is trusted as code. `check` refuses:
  - a name that overrides the fixed environment (`PATH`, `HOME`, `LANG`) or the loader (`LD_*`);
  - a name that looks like a credential (it contains `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `KEY` or
    `CREDENTIAL`), unless its value is an absolute path, as in `SOPS_AGE_KEY_FILE` or
    `GOOGLE_APPLICATION_CREDENTIALS`;
  - a value with credentials in a URL (`scheme://user:pass@…`, in `HTTPS_PROXY` for example).

  The point is that `pvebakery.yaml` isn't in `/etc/pve/priv`, and it often lives in git.
- **Source credentials live outside `secrets.dir`:** by convention in `/etc/pve/priv/pvebakery/sources/`. Anything
  in `secrets.dir` can be pushed into a guest by a template entry (`secrets: [op-token]` would pass `check`), so
  `check` refuses any absolute path in a source's `argv` or `env` that is in or under `secrets.dir`.
- **The same on every node.** `pvebakery.yaml` is per node (`/etc/pvebakery/`), so `secrets.sources` must be the same
  on every node that can be the runner. That's the same rule the config's other keys already live with.
- **Trusted as code.** Like `hooks.*` and `notify.command`, a source runs as root and is as trusted as the config
  itself.

## Tree: the new entry form

```yaml
# launch-templates/app.yml
secrets:
  - app.env                                          # a file in secrets.dir, as today
  - {from: deploy/app-key, as: deploy_key}           # a file under secrets.dir, as today
  - {source: op, ref: "op://<vault>/<item>/<field>", as: db-password}
secretRotation: auto                                 # optional; default by refresh strategy

# pipelines/app.yml
testSecrets:
  - test-token                                       # a file in secrets.dir, as today
  - {source: op, ref: "op://<vault>/<test-item>/<field>", as: api-token}
```

`schema.secret_source(s)` returns a small tuple in place of today's `(path, name)`: either `("file", path, name)` or
`("source", source, ref, name)`.

`check` refuses:

- a `source` that isn't in `secrets.sources`. This works the way `check` already refuses a recipe's `resolve:` that
  names an unknown `sources` entry, and it has the same consequence: `check` in CI needs the site config;
- a `ref` that isn't one line, is longer than 1024 characters, holds control characters, or **starts with `-`**
  (which could be read as an option by a wrapper that doesn't use `--`);
- an `as` that breaks today's name rules: `FLAT_NAME`, not named like a directory of code, each name once.

`check` never runs a source. It doesn't look for `secrets.dir` files today either.

## The `command` contract

| | |
|---|---|
| Runs | As root on the node running pvebakery (the runner, for refreshes and builds), with its fields filled in. No shell. In a **new session**: on a timeout the **whole process group** is killed, so a wrapper's `op` or `aws` child never outlives it |
| Environment | A fixed one: `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, `HOME=/root` and `LANG=C.UTF-8`, plus the source's `env`; nothing inherited. stdin is `/dev/null`, the working directory `/` |
| Success | Exit 0 with the value on stdout, taken **verbatim**. Nothing is trimmed, so the command must leave out any trailing newline the guest's software doesn't want. The value must be non-empty, **strictly** UTF-8 (output that isn't valid UTF-8 is a failure, not a replacement character) and at most 60 KiB ([the cap](#the-cap)) |
| Current value | The value as the provider holds it now, never a CLI's local copy or an agent's cache. Otherwise a rotation is missed silently |
| Temporary failure | Exit 75 (`EX_TEMPFAIL`), or a timeout: the manager is unreachable or rate-limited |
| Permanent failure | Any other exit, empty output, too much output, or output that isn't UTF-8: the ref is wrong, revoked or not readable |
| stderr | To the journal only (its last 3 lines, prefixed with the source's name), never to a notification. The journal can also be read by the `adm` and `systemd-journal` groups, not only by root, so the command must never print the value there |
| Its own credential | The command fetches it itself, from a file under `/etc/pve/priv/pvebakery/sources/`. pvebakery doesn't pass it in |

The runner is its own small function, not `common.run_capped`. `run_capped` decodes with `errors="replace"` and, on
a timeout, kills only the direct child. Both are fine for a build log, and neither is right here.

In practice every provider needs a wrapper, for at least one of these reasons:
- to drop a trailing newline;
- to pick one field out of a JSON value;
- to fetch its own credential;
- to tell "try again" from "wrong", which it does from stderr.

[secret-sources-providers.md](secret-sources-providers.md) works them through for each provider. The token sits in
the environment of the wrapper's process, which lives for a second. Only root can read that process's
`/proc/<pid>/environ`, and root can read the token file anyway. Because the process group is killed on a timeout, no
process holding the token outlives the call.

### The cap

The 60 KiB cap applies to **values from sources** and bounds what pvebakery holds and writes per secret. Values from
`secrets.dir` files are not capped, as today, so existing sites can't break.

Whether 60 KiB is actually needed for a VM is unconfirmed. Secrets are written with
`qm guest exec --pass-stdin`, and it isn't known whether that path shares the API's 64 KiB `input-data` limit. It
may allow more. The live validation settles it with a near-cap value written into a VM.

## The built-in `file` type, for testing

A source that reads its values from a local file instead of a manager:

```yaml
secrets:
  sources:
    op:                                   # the same name the tree uses in production
      type: file
      path: /etc/pve/priv/pvebakery/sources/test-secrets.yaml
```

```yaml
# test-secrets.yaml: ref -> value, the refs exactly as the tree writes them
"op://<vault>/<item>/password": not-a-real-password
"op://<vault>/<item>/app.env": |
  DB_HOST=db.example.com
  DB_USER=app
```

What it's for:

- **A test cluster runs the production tree unchanged.** The refs in the mapping can be any strings, so a test
  cluster's config maps the production source's name to a file.
- **It exercises the whole source path without a manager or a wrapper:** resolving up front, the memo, fingerprints
  and rotation (edit the file, then `refresh <name>`), and `testSecrets`. pvebakery's own tests use it for the same
  reasons, alongside a stub `command` for the exit codes.
- **It's a way to try sources out** before choosing a manager.

How it behaves:

- **Read on every resolve,** so an edit counts as a rotation.
- **Loaded the way `pvebakery.yaml` is:** one document, no aliases, no key twice, at most 1 MiB. Each value is a
  string held to the same cap and UTF-8 rule as a command's output.
- **Every failure is permanent,** whether the file is missing, the ref is missing, others can read the file, or it
  doesn't parse. A parse error is reported by **file and line only, never the YAML error's own text**, because that
  text quotes the offending line, which can be a value.
- **It refuses a file that group or others can read.** pvebakery doesn't check `secrets.dir`'s modes, but a test file
  is the kind most likely to have been made carelessly.

**It warns, because it isn't for production.** A file source brings back the second copy of every credential that
sources exist to remove. It warns in three places:

- **`check`** prints one `warning:` line per `file` source the tree uses, through the same mechanism as
  `schema.memory_warnings`. It never fails the check.
- **The journal** gets a line each time a launch or refresh resolves from one:
  `app: secret db-password from file source op (testing only)`.
- **The ✅ notification** for that refresh ends with `secrets from file source op: testing only`.

No switch silences these. A switch to silence them is exactly what would get copied into a production config.

## When and where secrets are resolved

**Once per guest per run, up front, and in one place:** `launch.refresh`.

- **What resolve returns.** `secretsrc.read_secrets(lt, log)` returns `{name: value}` for both kinds of entry, so a
  missing `secrets.dir` file is caught at the same point as a failing source.
- **Where the values go.** `launch.refresh` passes them to the guest object (`g.values`), and on to
  `containers.launch_ct` and `refresh_ct`. `push_secrets` and `push_identity` read `g.values[name]` instead of
  opening the file.
- **What's never kept.** Values are never written to disk on the node: no temp file, no state, no log line.

| Path | Resolved | Before |
|---|---|---|
| A refresh onto a new image (two-slots, same-identity VM, container) or a first launch | After the "up to date" return | The two-slots idle slot's destroy, the same-identity swap marker and stop, and a container's create or swap marker |
| A refresh by name on the same image | Beside `configdrift.forced_drift` | Deciding whether to swap ([Rotation](#rotation-fingerprints-and-refresh-by-name)) |
| The scheduled run's check of an up-to-date guest | Only for `secretRotation: auto` or `notify`, at most once a day per guest, after the up-to-date pass's own work (HA, notes, `sync_files`, the runner's registration) | Deciding whether to swap or warn. A failure here never skips that other work |
| `testSecrets` | In `pipeline.build`, where the files are read today | Any instance is made (as today) |
| Warm pools, template VMs | Never: they take no secrets | — |

**Moving the read up front fixed a gap (done in A1).** A same-identity VM read its `secrets.dir` files in
`prepare()`, after the stop, so a missing file meant downtime and a put-back. Now each path reads them just before
its first change to the guest, after any return that changes nothing, and the guest keeps running untouched. Other
`secrets.dir` reads (a `files` entry's `from`, a container's `hostKey`) still happen later; they aren't secrets
entries.

**One call per ref per run.**
- **The memo.** It's keyed by `(source, ref)` and kept on the run's log object (`RunLog`, and the build's log).
  It's dropped when the run ends.
- **Sources that use `{guest}`** are memoised per guest and ref instead, so every guest's read is its own. That
  matters for dynamic credentials (Vault database secrets), where guests that share a cached read would also share
  one credential.
- **Runs that each call the source.** Each run has its own memo. The scheduled timer fires twice (02:15 and 03:00,
  `units.py:72`), and each build refreshes its own guests (`pipeline.py:809`), so a ref can be read a few times a
  day. The rate-limit advice in the providers file is sized for that.

**A source that's down is skipped for the rest of the run.** After a source's first temporary failure in a run, its
remaining refs fail at once as temporary, without being run. Without that, 40 refs behind an unreachable host would
hold the run for 40 timeouts in a row.

**No batching in v1.** There's one invocation per distinct ref. See [Deferred](#deferred).

## Failure behaviour

A resolve failure happens before anything changes, so it is never held. Holding would only reduce repeat alerts, and
it would block recovery after a fix in the manager. Repeat alerts are deduplicated instead:

- **The guest is left untouched.** A failure is raised as
  `BuildFailed("refresh", "secret source", "<as>: source <name>, ref <ref>: exit <n>; the journal has its stderr")`.
  It never carries the value, the command's output or an exception's text.
- **`secretsrc` catches everything inside itself.** Every error, including YAML, Unicode and OS errors and a
  `TypeError`, becomes that sanitised `BuildFailed`. Otherwise the catch-alls in `refresh_one` (`launch.py:839-843`)
  and `build_locked` (`pipeline.py:755-760`) would put `str(e)` into Slack and `metrics.jsonl`.
- **Temporary failures alert once a day per source,** through `schedule.daily_warn` keyed `secret-source:<name>`.
  The key is namespaced so it never collides with a build source's `source:<name>`. The alert names the guests
  blocked: `secret source op unavailable: app, web, db not refreshed; retried each run`. After
  `warn.source_down_days`, the text says how long it has been down.
- **Permanent failures alert once a day per guest,** keyed `secret:<guest>`, naming the ref. Each one is a different
  thing to fix. The next run tries again; nothing waits on a hold.
- **No fallback to the last value.** Falling back would hide a revoked credential, and would mean keeping values on
  disk. There is one way an old value comes back by design: a same-identity put-back restores the old root, and the
  old secrets are on it.
- **`testSecrets`:**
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
| `auto` | Checks at most once a day. If a secret changed, it swaps the guest onto the same image, inside `refreshWindow`, and notifies `✅ app: secret db-password rotated: VM 9001 runs it` | `two-slots` |
| `notify` | Checks at most once a day, never swaps. If a secret changed, one ⚠️ a day: `app: secret db-password changed in op, not applied: <hints.refresh>` | `same-identity` |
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

## Threat model changes

- **Assets: a new row, "A secret source's credential."**
  - **What it is.** A service account token, a certificate and key, or a role's secret.
  - **Where it lives.** `/etc/pve/priv/pvebakery/sources/`, root-only, deliberately outside `secrets.dir`, so no
    template can push it into a guest. `check` refuses a source that reads its credential from `secrets.dir`.
  - **Why it matters.** It reaches whatever the manager account can read, and it works off the cluster too.
- **Residual risks: a new item, "A source's token outlives the cluster."**
  - Root on any node can already read every guest secret, so a token scoped to the guests' secrets adds no reader
    on the cluster.
  - But a stolen token keeps working elsewhere, and gets each new value after a rotation.
  - The advice: a dedicated vault, a read-only account that sees only it, network restrictions where the manager
    offers them, and rotating the token itself.
- **A tree author can name any ref the token reaches,** and have it written into a guest they define. Today they can
  do the same with any file in `secrets.dir`, so this adds no capability. What bounds it is the token's scope.
- **The `env` checks are a guard against mistakes,** not a boundary: the config is trusted as code.
- **Providers without a machine identity are out of scope.** A CLI that logs in as a user (Bitwarden's `bw`) needs a
  master password and a session on each node.
- **Availability.** The manager becomes a dependency of every launch and refresh that uses it, but never of a guest
  that's already running. An outage fails those launches and refreshes before any change, and they are retried.
- **Mitigations table: a new row.** "A secret that can't be resolved breaking a guest: resolved before any change,
  no fallback value. Code: `secretsrc.read_secrets`, `launch.refresh`."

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
  exit code. A wrong judgment is safe: either way the guest is untouched, retried, and alerted about once a day.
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
