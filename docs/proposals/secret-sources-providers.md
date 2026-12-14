# Secret sources against real providers

Status: proposal, a companion to [secret-sources.md](secret-sources.md). It checks the `command` contract against
the providers sites actually use, to see whether the pattern holds. Where it doesn't, it says what the design changes
to make it hold. The changes are folded into secret-sources.md, under
[Changes from testing against providers](secret-sources.md#changes-from-testing-against-providers).

The providers checked:

- 1Password
- LastPass
- AWS Secrets Manager
- AWS Systems Manager Parameter Store
- Azure Key Vault
- Azure App Configuration, the Parameter Store equivalent
- Bitwarden Secrets Manager and HashiCorp Vault, for comparison

The last section is the recipe for adding a provider that isn't listed.

## Verdict

The pattern holds for every provider: one argv, the ref as an argument, the value on stdout, and exit 75 for "try
again". No provider needs pvebakery to know its API. Two things in the first draft didn't hold, and one provider
fits badly.

- **"A line of config" was optimistic.** Every provider needed a wrapper, for at least one of four reasons:
  - **The trailing newline.** `aws --output text`, `az -o tsv` and `lpass show` all add one. Only `op read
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
- **LastPass works mechanically, but it fits badly.** It has no machine identity that can be scoped read-only: the
  credential is a whole user's master password. Its session lives on one node, so a runner failover breaks it until
  someone logs in again by hand. Bitwarden's Password Manager CLI (`bw`) has the same shape. The docs should rate
  these "works, not recommended".

## At a glance

| | 1Password | LastPass | AWS Secrets Manager | AWS Parameter Store | Azure Key Vault | Azure App Configuration |
|---|---|---|---|---|---|---|
| CLI | `op` | `lpass` | `aws` | `aws` | `az`, or `curl` to the REST API | `az`, or `curl` |
| Machine identity | Service account (read-only, scoped to chosen vaults) | **None**: a user's master password | IAM Roles Anywhere (an X.509 certificate), or an access key | Same as Secrets Manager | A service principal with a certificate; Azure Arc's managed identity | Same as Key Vault |
| Where that credential lives | A token file in `secrets.dir` | Master password file and **per-node session state** | Certificate and key in `secrets.dir`; the AWS config file via `env` | Same as Secrets Manager | Certificate in `secrets.dir`; the az config directory via `env` | Same as Key Vault |
| Ref | `op://<vault>/<item>/<field>` (native) | `<item id or path>#<field>` | `<secret id or ARN>[#<json key>]` | `<parameter name>` | `<vault>/<secret>[/<version>]` | `<store>/<key>[@<label>]` |
| Size limit | Generous | Generous | 64 KB: **above pvebakery's 60 KiB cap**, refused clearly | 4 KB, or 8 KB for advanced parameters | 25 KB | 10 KB |
| Trailing newline | Avoidable (`--no-newline`) | Added | Added by `--output text` | Added by `--output text` | Added by `-o tsv` | Added by `-o tsv` |
| Fresh value every call | Yes | **Only with `--sync=now`** (it keeps a local copy of the vault) | Yes | Yes | Yes | Yes, but a Key Vault reference must be followed |
| Throttling vs not found | Both exit 1 | Both exit 1 | Both exit 254 | Both exit 254 | Both exit 1 | Both exit 1 |
| Batch read | No | No | `batch-get-secret-value` | `get-parameters` (10 at a time) | No | `kv list` with a filter |
| Fit | Good | **Poor** | Good | Good | Good | Good, for config rather than secrets |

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
OP_SERVICE_ACCOUNT_TOKEN=$(cat /etc/pve/priv/pvebakery/secrets/op-token) || exit 1
export OP_SERVICE_ACCOUNT_TOKEN
err=$(mktemp) || exit 75
trap 'rm -f "$err"' EXIT
op read --no-newline -- "$1" 2>"$err" && exit 0
cat "$err" >&2
grep -qiE 'rate limit|too many requests|timeout|connection|EOF|5[0-9][0-9]' "$err" && exit 75
exit 1
```

- **Holds cleanly.** A service account is read-only and sees only the vaults it's granted, which is exactly what
  the threat model advises.
- **Rate limits.** Service accounts have hourly and daily request limits, which depend on the plan. The per-run memo
  keeps a `refresh_all` to one call per distinct ref.
- **Errors.** `op` exits 1 for everything, so the wrapper reads stderr to choose 75.
- **Install.** `op` is a single binary. 1Password publishes an apt repository; it must be on every node that can be
  the runner.

## LastPass

```yaml
    lastpass:
      type: command
      argv: [/usr/local/sbin/pvebakery-lpass, "{ref}"]
      env: {LPASS_HOME: /root/.lpass-pvebakery}
```

```sh
#!/bin/sh
# Prints LastPass item $1 (<id or path>#<field>, field default "password") exactly.
set -u
item=${1%%#*}; field=${1#*#}; [ "$field" = "$1" ] && field=password
lpass status -q || { echo "not logged in on $(hostname): lpass login --trust <user>, by hand" >&2; exit 1; }
if [ "$field" = password ]; then v=$(lpass show --sync=now --password -- "$item") || exit 75
else v=$(lpass show --sync=now --field="$field" -- "$item") || exit 75; fi
printf %s "$v"
```

Here the pattern holds mechanically, but the provider strains the design's security assumptions:

- **No machine identity.** LastPass has no service account and no read-only API token for vault items. The
  credential is a user's master password. The best you can do is a dedicated user that only has the items shared
  into it from a shared folder. That is still a full login, usually with MFA turned off or "trusted" on the node, and
  one that can change what it sees.
- **Session state on one node.** `lpass login` is interactive (master password, then MFA), and the session it
  leaves lives under `LPASS_HOME` on that node, not in the cluster filesystem. When the runner moves (`runner.check`),
  the new runner has no session and every resolve fails until someone logs in there. To avoid that, log in on every
  runner-eligible node in advance; sessions then expire on their own schedule.
- **A local copy of the vault.** `lpass` reads from a local copy unless it's told to sync. Without `--sync=now`, a
  rotation is missed silently. The contract now says outright that the value must be current.
- **Errors.** `lpass` doesn't separate an outage from a missing item, so the wrapper treats any failure after a
  successful `status` as temporary (75). A wrong ref is then retried and alerts on every run instead of being held.
  That is noisy but safe: see
  [the cost of a wrong exit code](secret-sources.md#changes-from-testing-against-providers).

Bitwarden's Password Manager CLI (`bw`, with `bw unlock` and `BW_SESSION`) has the same shape and the same verdict.
Bitwarden's *Secrets Manager* (`bws`, below) does not.

## AWS Secrets Manager

```yaml
    aws-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws-sm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/aws/config}
```

The AWS config file (in `/etc/pve/priv`, so every node has it) gets its credentials from IAM Roles Anywhere. The
certificate and key sit beside it, so there is no long-lived access key:

```ini
[profile pvebakery]
credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /etc/pve/priv/pvebakery/aws/node.pem --private-key /etc/pve/priv/pvebakery/aws/node.key --trust-anchor-arn <arn> --profile-arn <arn> --role-arn <arn>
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
    if p.returncode != 0:   # 254 for any service error, throttling and not-found alike: stderr says which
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
- **Errors.** Exit 254 covers throttling, access denied and not found alike, so the decision is made on stderr.

## AWS Systems Manager Parameter Store

```yaml
    ssm-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws-ssm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/aws/config}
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

## Azure Key Vault

```yaml
    akv:
      type: command
      argv: [/usr/local/sbin/pvebakery-akv, --tenant, <tenant id>, --client, <app id>, "{ref}"]
      env: {AZURE_CONFIG_DIR: /run/pvebakery-az}
```

There are two ways to log in from a Proxmox node, which isn't an Azure VM and so has no instance metadata:

- **A service principal with a certificate.** The certificate goes in `secrets.dir`. The wrapper runs
  `az login --service-principal -u <app> --tenant <tenant> --certificate <pem>` into a config directory under `/run`
  (`AZURE_CONFIG_DIR`, so `az`'s token cache isn't in `/root` and doesn't outlive a reboot), then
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

## Azure App Configuration

```yaml
    appconfig:
      type: command
      argv: [/usr/local/sbin/pvebakery-appconfig, --tenant, <tenant id>, --client, <app id>, "{ref}"]
      env: {AZURE_CONFIG_DIR: /run/pvebakery-az}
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
refs in any provider's syntax, so a test cluster maps `op`, `aws-prod` or `akv` to a file and runs the production
tree unchanged. pvebakery warns wherever it's used: in `check`, in the journal, and in the refresh's notification.
See [the built-in `file` type](secret-sources.md#the-built-in-file-type-for-testing).

## For comparison: Bitwarden Secrets Manager and HashiCorp Vault

- **Bitwarden Secrets Manager.** `bws secret get <id>` with `BWS_ACCESS_TOKEN` read from a file, and `.value`
  read from its JSON. A machine account is read-only and scoped to projects, so it fits as well as 1Password.
- **HashiCorp Vault.** `vault kv get -field=<field> <path>`. The wrapper logs in with AppRole or a certificate from
  `secrets.dir` (`vault login -method=cert`), with `VAULT_ADDR` and `VAULT_CACERT` set via `env`. If a Vault agent
  caches values, the wrapper should read from Vault directly, not through the agent's cache, so a rotation isn't
  missed.

## Adding a provider that isn't listed

Nothing in pvebakery changes. A new provider is a wrapper, and it is ready once it passes the same contract the
reference wrappers do:

1. **Choose the ref.** Use the provider's native id, plus `#<field>` if its values are JSON. The ref is in the tree,
   so it must not hold anything secret.
2. **Choose the machine identity.** Prefer one that is read-only, scoped to the guests' secrets, and stored as a
   file in `secrets.dir`, so every node has it. Avoid identities that need a login session on each node (see
   [LastPass](#lastpass)).
3. **Write the wrapper**, starting from the AWS one above:
   - print exactly the value, with no trailing newline;
   - read the current value, never a cache;
   - exit 75 for throttling, timeouts, 5xx errors and network errors, and 1 for anything else;
   - write diagnostics to stderr, never the value, and never an exception's text from code that saw it;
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
- **"Try again" is the wrapper's judgment, from stderr.** Getting it wrong is safe either way:
  - a temporary failure misread as permanent puts the guest on hold until `refresh <name>`;
  - a permanent failure misread as temporary alerts on every run until it's fixed.

  Neither changes a guest or uses a stale value.
- **"Current, not cached" goes into the contract.** `lpass` and caching agents would otherwise miss a rotation
  silently.
- **Per-source settings go in argv** (region, profile, tenant) **and `env`** (config paths, a proxy). Secrets go in
  neither: `env` refuses names that look like credentials.
- **The provider's CLI and credential must work on every node that can be the runner.** Credentials in
  `/etc/pve/priv` are on every node already. CLIs and per-node sessions aren't. The contract test is the way to check
  each node.
- **Binary values are stored as base64 text and decoded in the guest.** A later `encoding: base64` on a template's
  secret entry could have pvebakery decode it before writing, but only if guests keep needing it.
