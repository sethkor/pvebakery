# Secret sources against real providers

Status: proposal, a companion to [secret-sources.md](secret-sources.md). It checks the `command` contract against
the providers sites actually use, to see whether the pattern holds. Where it doesn't, it says what the design changes
to make it hold. The changes are folded into secret-sources.md, under
[Changes from testing against providers](secret-sources.md#changes-from-testing-against-providers).

The providers checked:

- 1Password
- AWS Secrets Manager
- AWS Systems Manager Parameter Store
- HashiCorp Vault and OpenBao (phase 2)
- Azure Key Vault and Azure App Configuration, the Parameter Store equivalent (phase 3)
- SOPS with age, Google Cloud Secret Manager and Bitwarden Secrets Manager (phase 4), with a list of others checked
  against the recipe

Phase 1 ships reference wrappers for 1Password and the two AWS services. Each later phase is wrappers, stubs, tests
and docs only, with no change to pvebakery's code.

The last section is the recipe for adding a provider that isn't listed.

## Verdict

The pattern holds for every provider: one argv, the ref as an argument, the value on stdout, and exit 75 for "try
again". No provider needs pvebakery to know its API. Three things in the first draft didn't hold.

- **"A line of config" was optimistic.** Every provider needed a wrapper, for at least one of four reasons:
  - **The trailing newline.** `aws --output text` and `az -o tsv` both add one. Only `op read
    --no-newline` can leave it out.
  - **Picking one field out of a JSON secret.** AWS Secrets Manager key/value secrets, Bitwarden's JSON output, and
    App Configuration's Key Vault references all need it.
  - **Getting the provider's own credential.** That means a token file, a certificate-based login, or a session.
  - **Telling "try again" from "wrong".** No provider's CLI has an exit code that separates throttling or an outage
    from "not found" or "access denied". The wrapper has to read stderr.

  So wrappers are the normal case. pvebakery should ship tested reference wrappers rather than leave every site to
  write its own, and it gains a `pvebakery secret-source test` command so a new provider can be checked against the
  contract.
- **The fixed environment was too strict.** A node behind an HTTP proxy needs `HTTPS_PROXY`. The AWS and Azure CLIs
  want their config directory pointed somewhere other than `/root`. A source therefore gets an optional `env` of
  non-secret variables.
- **A provider needs a machine identity.** Password managers whose CLI logs in as a user (Bitwarden's `bw`, for
  example) need a master password and a login session kept on one node, so a runner failover breaks resolving
  until someone logs in again by hand. They're out of scope: the docs say to use the provider's machine-identity
  product instead (Bitwarden Secrets Manager's `bws` rather than `bw`).

## At a glance

| | 1Password | AWS Secrets Manager | AWS Parameter Store | Azure Key Vault (phase 3) | Azure App Configuration (phase 3) |
|---|---|---|---|---|---|
| CLI | `op` | `aws` | `aws` | `az`, or `curl` to the REST API | `az`, or `curl` |
| Machine identity | Service account (read-only, scoped to chosen vaults) | IAM Roles Anywhere (an X.509 certificate), or an access key | Same as Secrets Manager | A service principal with a certificate; Azure Arc's managed identity | Same as Key Vault |
| Where that credential lives | A token file in `sources/`* | Certificate and key in `sources/`; the AWS config file via `env` | Same as Secrets Manager | Certificate in `sources/`; a per-source az config directory via `env` | Same as Key Vault |
| Ref | `op://<vault>/<item>/<field>` (native) | `<secret id or ARN>[#<json key>]` | `<parameter name>` | `<vault>/<secret>[/<version>]` | `<store>/<key>[@<label>]` |
| Size limit | Generous | 64 KB: **above pvebakery's 60 KiB cap**, refused clearly | 4 KB, or 8 KB for advanced parameters | 25 KB | 10 KB |
| Trailing newline | Avoidable (`--no-newline`) | Added by `--output text` | Added by `--output text` | Added by `-o tsv` | Added by `-o tsv` |
| Fresh value every call | Yes | Yes | Yes | Yes | Yes, but a Key Vault reference must be followed |
| Throttling vs not found | Both exit 1 | Both exit 254 (connection errors 255) | Both exit 254 (connection errors 255) | Both exit 1 (possibly 3 for a missing resource: unconfirmed) | Same as Key Vault |
| Batch read | No | `batch-get-secret-value` | `get-parameters` (10 at a time) | No | `kv list` with a filter |
| Fit | Good | Good | Good | Good | Good, for config rather than secrets |

\* `sources/` is `/etc/pve/priv/pvebakery/sources/`: root-only and on every node, and deliberately outside
`secrets.dir`, so no launch template can push a source's credential into a guest. `check` refuses a source whose
`argv` or `env` names a path in `secrets.dir`.

## 1Password

```yaml
secrets:
  sources:
    op:
      type: command
      argv: [/usr/local/sbin/pvebakery-op, "{ref}"]
```

```sh
#!/bin/sh
# Prints 1Password ref $1 exactly. Exit 75: 1Password unreachable or rate-limited.
set -u
OP_SERVICE_ACCOUNT_TOKEN=$(cat /etc/pve/priv/pvebakery/sources/op-token) || exit 1
export OP_SERVICE_ACCOUNT_TOKEN
err=$(mktemp) || exit 75
trap 'rm -f "$err"' EXIT
op read --no-newline -- "$1" 2>"$err" && exit 0
cat "$err" >&2
grep -qiE 'rate limit|too many requests|timed? ?out|connection (refused|reset)|no such host|EOF|(status|http)[^0-9]{0,3}5[0-9]{2}' "$err" && exit 75
exit 1
```

- **Holds cleanly.** A service account is read-only and sees only the vaults it's granted, which is exactly what
  the threat model advises.
- **Rate limits.** Service accounts have hourly and daily request limits, which depend on the plan. The per-run memo
  keeps each run to one call per distinct ref. But the scheduled timer fires twice a day, builds run refreshes of
  their own, and a once-a-day rotation check adds more, so budget for a few calls per ref per day.
- **Caching.** Unconfirmed: recent `op` versions have a `--cache` option and a cache daemon. If yours does, the
  wrapper passes `--cache=false`. That keeps to "current, not cached", and leaves no long-lived process holding the
  token.
- **Errors.** `op` exits 1 for everything, so the wrapper reads stderr to choose 75.
- **Install.** `op` is a single binary. 1Password publishes an apt repository; it must be on every node that can be
  the runner.

## AWS Secrets Manager

```yaml
    aws-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws-sm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}
```

The AWS config file (in `/etc/pve/priv`, so every node has it) gets its credentials from IAM Roles Anywhere. The
certificate and key sit beside it, so there is no long-lived access key:

```ini
[profile pvebakery]
credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /etc/pve/priv/pvebakery/sources/aws/node.pem --private-key /etc/pve/priv/pvebakery/sources/aws/node.key --trust-anchor-arn <arn> --profile-arn <arn> --role-arn <arn>
```

This is the hardest of the common wrappers, so here it is in full: it shows everything a wrapper may have to do.

```python
#!/usr/bin/python3 -I
"""pvebakery secret source: AWS Secrets Manager. argv: [aws options…] <ref>, ref <secret id or ARN>[#<json key>].
Prints the value exactly; exit 75 when AWS is unreachable or throttling, 1 for anything else."""
import json
import subprocess
import sys

TEMPORARY = ("Throttling", "TooManyRequests", "RequestLimitExceeded", "ServiceUnavailable", "InternalServiceError",
             "Could not connect to the endpoint URL", "Connect timeout", "Read timeout")


def main(args):
    *opts, ref = args
    secret_id, _, key = ref.partition("#")
    try:
        p = subprocess.run(["aws", *opts, "secretsmanager", "get-secret-value", f"--secret-id={secret_id}",
                            "--output", "json"], capture_output=True, text=True, timeout=25, check=False)
    except subprocess.TimeoutExpired:
        return 75
    if p.returncode != 0:   # 254 for any service error, 255 for a connection error: stderr says which
        sys.stderr.write(p.stderr[-2000:])
        return 75 if any(t in p.stderr for t in TEMPORARY) else 1
    try:
        doc = json.loads(p.stdout)
        value = doc["SecretString"]
        if key:
            value = json.loads(value)[key]
    except (ValueError, KeyError, TypeError):   # never the exception's text: it could quote the secret
        print(f"{ref}: not a string secret{' with that key' if key else ''} (a binary one: store it base64)",
              file=sys.stderr)
        return 1
    sys.stdout.write(value if isinstance(value, str) else json.dumps(value))
    return 0


sys.exit(main(sys.argv[1:]))
```

- **Several sources, one wrapper.** Two AWS accounts are two entries with different `--profile` and `--region`
  options. The argv carries per-source settings, which is something the draft hadn't tested.
- **Picking a field.** `#<json key>` picks one field of a key/value secret. Every wrapper whose provider stores JSON
  should use the same convention: `<native id>[#<field>]`.
- **Binary secrets.** `SecretBinary` is refused. The contract is UTF-8 text, so a binary secret is stored as base64
  text and the guest decodes it. See [the open point on binary](#what-carries-over-to-any-provider).
- **Size.** A secret over 60 KiB (the limit is 64 KB) is refused by pvebakery's cap, with a clear error, never cut
  short.
- **Errors.** Exit 254 covers throttling, access denied and not found alike (connection errors are 255), so the
  decision is made on stderr.

## AWS Systems Manager Parameter Store

```yaml
    ssm-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws-ssm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}
```

It's the same wrapper as Secrets Manager, with the call changed to
`aws ssm get-parameter --name=<ref> --with-decryption --output json`, reading `Parameter.Value` and with no
`#<key>`.

- **Holds.** The ref is the parameter's path (`/app/prod/db-password`).
- **Permissions.** A `SecureString` also needs `kms:Decrypt` on its key: a missing grant shows up as a permanent
  failure, which is right.
- **Secrets Manager through Parameter Store.** `/aws/reference/secretsmanager/<name>` reads a Secrets Manager secret
  through this source.
- **Sizes and limits.** Values are small (4 or 8 KB). The default throughput limit is ample with the per-run memo.

## Azure Key Vault (phase 3)

Checked now so the pattern is known to hold; its reference wrapper and stub tests come in phase 3.

```yaml
    akv:
      type: command
      argv: [/usr/local/sbin/pvebakery-akv, --tenant, <tenant id>, --client, <app id>, "{ref}"]
      env: {AZURE_CONFIG_DIR: /run/pvebakery-az-akv}
```

There are two ways to log in from a Proxmox node, which isn't an Azure VM and so has no instance metadata:

- **A service principal with a certificate.** The certificate goes in `sources/`. The wrapper runs
  `az login --service-principal -u <app> --tenant <tenant> --certificate <pem>` into a config directory under `/run`
  (`AZURE_CONFIG_DIR`, so `az`'s token cache isn't in `/root` and doesn't outlive a reboot). That cache is an
  on-disk credential, root-only on tmpfs, and each source has **its own directory**, so two sources with different
  principals can't overwrite each other's login. Then
  `az keyvault secret show --vault-name <vault> --name <secret> [--version <v>] --output json`, and reads `.value`.
- **Azure Arc's managed identity.** If the node is Arc-enabled, there's no certificate to manage, but it depends on
  the Arc agent running on every runner-eligible node. Check that your `az` version supports `az login --identity`
  there.

Points:

- **Holds.** The ref `<vault>/<secret>[/<version>]` keeps the vault in the ref, so one source covers many vaults
  that the principal can read.
- **`az` is heavy and slow to start** (a second or two per call, and it's a Python application of its own). A
  wrapper can instead fetch a token from `login.microsoftonline.com` with the certificate and call the REST API with
  `curl`. That gives the same contract with a lighter install.
- **Errors.** `az` exits 1 for a 429 and for a 403 alike, so the wrapper reads stderr for `429`, `Throttled`,
  `ServiceUnavailable` and connection errors to choose 75.
- **Size.** 25 KB is well under the cap.

## Azure App Configuration (phase 3)

Phase 3, together with Key Vault.

```yaml
    appconfig:
      type: command
      argv: [/usr/local/sbin/pvebakery-appconfig, --tenant, <tenant id>, --client, <app id>, "{ref}"]
      env: {AZURE_CONFIG_DIR: /run/pvebakery-az-appconfig}
```

The login is the same as Key Vault's. The read is `az appconfig kv show --name <store> --key <key> [--label <label>]
--auth-mode login --output json`. The ref is `<store>/<key>[@<label>]`.

- **Key Vault references.** A key can hold a reference to a Key Vault secret instead of a value. You can tell from
  its content type (`application/vnd.microsoft.appconfig.keyvaultref+json`), and its value is JSON with the secret's
  `uri`. The wrapper must follow it (`az keyvault secret show --id <uri>`) and print the secret, never the reference.
  If a wrapper printed the reference, the guest would get a URL where it expected a password, and no check would
  catch it. The reference wrappers handle this, and their tests cover it.
- **Better for configuration than for secrets.** It holds plain configuration happily, and a template's `files` is
  usually the better place for that. Use it as a source mainly for its Key Vault references.

## The built-in `file` type

The built-in `file` type isn't a provider; it is for test clusters and trying sources out. Its mapping file takes
refs in any provider's syntax, so a test cluster maps `op`, `aws-prod` or `vault` to a file and runs the production
tree unchanged. pvebakery warns wherever it's used: in `check`, in the journal, and in the refresh's notification.
See [the built-in `file` type](secret-sources.md#the-built-in-file-type-for-testing).

## HashiCorp Vault and OpenBao (phase 2)

```yaml
    vault:
      type: command
      argv: [/usr/local/sbin/pvebakery-vault, --role, pvebakery, --guest, "{guest}", "{ref}"]
      env: {VAULT_ADDR: "https://vault.example.com:8200", VAULT_CACERT: /etc/pve/priv/pvebakery/sources/vault/ca.pem}
```

OpenBao is a fork of Vault with the same API, so one wrapper serves both, calling `bao` instead of `vault` where
that's the CLI installed.

- **Machine identity: a certificate.** The node logs in with TLS certificate auth, using a certificate and key in
  `sources/`: `vault login -method=cert -token-only -client-cert=… -client-key=…`. The wrapper keeps the token it
  gets only in the environment of the one read that follows, and never writes `~/.vault-token`. AppRole works too,
  with its secret ID in a file. The role's policy should be read-only on the guests' paths, with a short token TTL.
- **Ref:** `<mount>:<path>#<field>`. The `:` separates the mount explicitly, because `<mount>/<path>` is ambiguous
  when mounts are nested. The read is `vault kv get -mount=<mount> -field=<field> <path>`. Whether `-field`
  adds a trailing newline is what `secret-source test` exists to catch.
- **Freshness.** Read from Vault itself, not through a Vault agent's cache, or a rotation is missed.
- **Errors.** API errors (403, 404, 429 and 5xx alike) share one exit code, so the wrapper reads stderr: 429, 5xx,
  `sealed` and connection errors give 75.
- **Audit.** `{guest}` lets the wrapper tag each read with a request header that Vault's audit device is set to
  record (`sys/config/auditing/request-headers`). The exact mechanism, through the CLI or by calling the API
  directly, is settled in phase 2.
- **Dynamic secrets** (database credentials Vault mints per read) fit too. Every resolve is a new value, so with
  `secretRotation: auto` or `notify` the daily check would always find a change. Use `manual` for those: each refresh
  gets fresh credentials anyway.

## Phase 4

### SOPS with age

```yaml
    sops:
      type: command
      argv: [/usr/local/sbin/pvebakery-sops, "{ref}"]
      env: {SOPS_AGE_KEY_FILE: /etc/pve/priv/pvebakery/sources/sops/age.key}
```

Secrets live encrypted in git, for example beside the tree, which is already checked out on every node, and are
decrypted on the node with an age key in `/etc/pve/priv`.

- **Ref:** `<file under a fixed directory>#<key path>`. The read is
  `sops --decrypt --extract '["<key>"]' <file>`. The wrapper refuses a file outside its directory, as `secrets.dir`
  entries refuse `..`.
- **No service.** No network and no rate limits, and every failure is permanent.
- **Rotation is a git change.** Re-encrypt the file, merge, and pull on the nodes. A rotation then reaches guests
  like any other: with `auto`, at the daily run; with `notify` or `manual`, by name.
- **Production-grade.** Unlike the `file` type, the file is encrypted, and only the age key, which is root-only on
  the nodes, decrypts it. Whoever can write the repository can change a secret: the same trust as the tree itself.

### Google Cloud Secret Manager

`gcloud secrets versions access <version> --secret=<name> --project=<project>`. The ref is
`<project>/<name>[@<version>]`, with `latest` the default; `#<field>` applies for JSON values.

- **Machine identity.** A service account key file, which the wrapper points gcloud at itself, or workload identity
  federation from a certificate or another cloud's identity, which avoids a long-lived key.
- **Errors.** gcloud also exits 1 for everything, so stderr decides.
- **Size.** Secret Manager allows 64 KiB, above pvebakery's 60 KiB cap, as AWS Secrets Manager does: a larger value
  is refused clearly. Unconfirmed: whether `versions access` adds a trailing newline. `secret-source test` shows it.

### Bitwarden Secrets Manager

`bws secret get <id>` with `BWS_ACCESS_TOKEN` read from a file, and `.value` read from its JSON. A machine account
is read-only and scoped to projects, so it fits as well as 1Password. **Vaultwarden, the self-hosted Bitwarden
server, doesn't serve Secrets Manager:** `bws` needs Bitwarden's own service.

### Checked against the recipe, no reference wrapper

Each of these has a machine identity and a CLI or API that prints a value, so the recipe below covers it:

- **Infisical,** which is open source and self-hostable, with machine identities and `infisical secrets get`;
- **Doppler,** with service tokens;
- **Keeper Secrets Manager,** with `ksm` and a device config;
- **CyberArk Conjur;**
- **Akeyless.**

## Adding a provider that isn't listed

Nothing in pvebakery changes. A new provider is a wrapper, and it is ready once it passes the same contract the
reference wrappers do:

1. **Choose the ref.** Use the provider's native id, plus `#<field>` if its values are JSON. The ref is in the tree,
   so it must not hold anything secret.
2. **Choose the machine identity.** Prefer one that is read-only, scoped to the guests' secrets, and stored as a
   file in `/etc/pve/priv/pvebakery/sources/`, so every node has it and no template can push it into a guest. Avoid a user login with a session kept on each node: a runner failover
   breaks it.
3. **Write the wrapper**, starting from the AWS one above:
   - print exactly the value, with no trailing newline;
   - read the current value, never a cache;
   - exit 75 for throttling, timeouts, 5xx errors and network errors, and 1 for anything else;
   - write diagnostics to stderr, never the value, and never an exception's text from code that saw it;
   - pass refs as arguments after `--` where the CLI allows (`check` also refuses refs starting with `-`);
   - finish well inside the source's `timeout`.
4. **Install it on every node that can be the runner**, together with the provider's CLI.
5. **Check it on each of those nodes:** `pvebakery secret-source test <source> <ref>`. It runs the source as a
   resolve would and reports the outcome, without the value:
   - the exit and how it was classed (ok, temporary or permanent);
   - the time taken against the timeout;
   - whether the output is non-empty, UTF-8 and within 60 KiB;
   - a warning if the output ends in a newline.
6. **Optionally, contribute it** to `examples/secret-sources/`, with a stub of the provider's CLI for the tests:
   success, a JSON field, not found, throttled, a hang, and oversized output.

## What carries over to any provider

These are the general findings behind the amendments to secret-sources.md:

- **A wrapper is normal**, so pvebakery ships tested reference wrappers and a contract test, rather than promising
  one line of config.
- **"Try again" is the wrapper's judgment, from stderr.** Getting it wrong is safe: either way the failure changes
  nothing, is retried at the next run, and is alerted about once a day. Only the wording of the alert differs:
  "source unavailable" per source, or "ref failed" per guest.
- **"Current, not cached" goes into the contract.** A CLI that keeps a local copy, or a caching agent in front of
  the provider, would otherwise miss a rotation silently.
- **Per-source settings go in argv** (region, profile, tenant) **and `env`** (config paths, a proxy). Secrets go in
  neither: `env` refuses names that look like credentials (unless the value is a path) and URLs with credentials in
  them.
- **The provider's CLI and credential must work on every node that can be the runner.** Credentials in
  `/etc/pve/priv` are on every node already. The CLIs aren't. The contract test is the way to check
  each node.
- **Binary values are stored as base64 text and decoded in the guest.** A later `encoding: base64` on a template's
  secret entry could have pvebakery decode it before writing, but only if guests keep needing it.
