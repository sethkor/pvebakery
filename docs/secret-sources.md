# Secret sources: the reference wrappers

A secret source runs a command that prints one secret's value ([config.md](config.md#secretssources) has the keys and
the command contract). For most providers that command is a small wrapper around the provider's CLI, so pvebakery
ships tested ones in [examples/secret-sources/](../examples/secret-sources/):

| Provider | Wrapper | Ref |
|---|---|---|
| [1Password](#1password) | `pvebakery-op.sh` (sh) | `op://<vault>/<item>/<field>` |
| [AWS Secrets Manager](#aws-secrets-manager-and-parameter-store) | `pvebakery-aws.py secretsmanager` (Python) | `<secret name or ARN>[#<json key>]` |
| [AWS Systems Manager Parameter Store](#aws-secrets-manager-and-parameter-store) | `pvebakery-aws.py ssm` (Python) | `<parameter name>[#<json key>]` |

Each is tested against a stub of its provider's CLI (`tests/test_secret_wrappers.py`): the value exactly, a field, not
found, throttled, unreachable, a hang, too much output and a value ending in a newline. A provider that isn't listed
needs a wrapper of its own: start from the closest one here.

## Installing one

On **every node that can be the runner** (a source runs on whichever node is the runner when a guest is refreshed):

1. Install the provider's CLI (each section says how).
2. Copy the wrapper, without its suffix, so the config doesn't name the language. `install.sh` has put a copy on
   the node already, in the version's `examples/secret-sources/` under `/usr/local/lib/pvebakery/`:

   ```sh
   cd /usr/local/lib/pvebakery/current/examples/secret-sources
   install -o root -g root -m 0755 pvebakery-op.sh /usr/local/sbin/pvebakery-op
   install -o root -g root -m 0755 pvebakery-op-check.py /usr/local/sbin/pvebakery-op-check
   install -o root -g root -m 0755 pvebakery-aws.py /usr/local/sbin/pvebakery-aws
   ```

3. Check it: `pvebakery secret-source test <source> <ref>`, as root. It reads the ref as a refresh would and reports
   everything but the value ([config.md](config.md#secretssources)). For 1Password, `pvebakery-op-check` also checks
   the token and which vaults it reads, with nothing in `pvebakery.yaml` yet ([1Password](#1password)).

The provider's credential goes once in `/etc/pve/priv/pvebakery/sources/`: `/etc/pve/priv` is root-only and on every
node already, and it's outside `secrets.dir`, so no launch template can push it into a guest (`check` refuses a
source that names a path in `secrets.dir`).

## What every reference wrapper does

- **Prints the value exactly,** with no newline added. A newline that's part of the value stays, and `secret-source
  test` warns about it.
- **Reads the current value,** never a cached copy, so a rotation is never missed.
- **Exits 75 for "try again"** (throttling, the provider's own 5xx errors, timeouts, the network), and 1 for
  anything else. No provider's CLI says which by its exit status, so the wrapper judges from the CLI's stderr, and
  never from a name the message quotes. A wrong guess leaves the guest untouched either way, and the read is retried
  at the next run. But a temporary failure counts against the whole source: its other refs are skipped for the rest
  of that run, and it's alerted about per source ("source unavailable", with `warn.source_down_days`), where a
  permanent one is alerted about per guest. So the wrappers count only a clear sign as temporary.
- **Says why on stderr,** whose last lines go to the journal; never the value, and never an exception's text from
  code that saw it.
- **Passes the ref as one argument** after `--`, or joined to its option, so a ref can't become an option.
- **Has no timeout of its own:** the source's `timeout` ends the wrapper and the CLI together (the whole process
  group).

## 1Password

```yaml
secrets:
  sources:
    op:
      type: command
      argv: [/usr/local/sbin/pvebakery-op, "{ref}"]
```

- **Ref:** 1Password's own secret reference, `op://<vault>/<item>/<field>`, which names one field already (copy it
  from the item's field menu, "Copy Secret Reference"). Prefer the IDs form, `op://<vault id>/<item id>/<field id>`
  (`pvebakery-op-check --item` lists them): 1Password counts about three requests for a read by names and one by
  IDs, against limits that can be shared by the whole account.
- **Machine identity:** a [service account](https://developer.1password.com/docs/service-accounts/) with read
  access to one vault, kept for guests' secrets alone (next point). The wrapper reads its token and passes it to
  `op` in its environment, never on a command line. A user login (a session on one node) isn't used: a runner
  failover would break it.
- **A vault of its own, for guests' secrets only.** A service account's access is granted per vault, never per
  item, field or ref: its token reads **every item in every vault it's granted**, whatever refs your launch
  templates name. And the token sits in `/etc/pve/priv`, so root on any node can copy it and use it from anywhere
  until it's revoked. Grant it a vault that also holds other credentials (admin passwords, signing keys, other
  systems' API keys) and a compromised node gives all of those away too. With a vault of its own, the most it can
  give away is what the guests are given anyway. A service account's vaults can't be changed once it's made, so
  choose before creating it; `pvebakery-op-check` (below) warns when a token reads more than one.
- **Putting the token on the cluster:** as root on **any one node**, with a prompt that doesn't echo it:

  ```sh
  mkdir -p /etc/pve/priv/pvebakery/sources
  cd /etc/pve/priv/pvebakery/sources
  systemd-ask-password --echo=no --timeout=0 -n "1Password service account token:" > op-token.new &&
    test -s op-token.new && mv op-token.new op-token
  rm -f op-token.new
  ```

  Paste the token at the prompt and press Enter. `--echo=no` shows nothing, not even a `*` per character; nothing lands
  in the shell's history; `--timeout=0` waits as long as you need; and `-n` leaves out a trailing newline (the wrapper
  would drop one anyway). The token goes to `op-token.new` and replaces `op-token` only once it's all there and not
  empty, so a cancelled prompt or an empty paste leaves the current token as it was, and the `rm` leaves no `.new`
  behind. Once is enough: `/etc/pve` is the cluster filesystem, so the file is on every node at once, and
  `/etc/pve/priv` is readable by root only. The cluster must be quorate, since `/etc/pve` is read-only without quorum.
  There's no place in the Proxmox VE web UI for this: its API tokens are credentials for the Proxmox API that Proxmox
  generates itself, and the secrets other screens take (storage passwords, ACME credentials) serve only that feature.
- **Checking it:** `pvebakery-op-check`, as root on each node that can be the runner (copied there as
  [Installing one](#installing-one) says). It shows the `op` version, which vaults the token reads, its rate limits,
  an item's fields with each one's ref by ID, and each ref's size, never the token or a value; `op` runs with a
  throwaway config directory, removed again. It needs nothing in `pvebakery.yaml`, so it works before the source is
  set up:

  ```sh
  pvebakery-op-check --item '<item>' --vault '<vault>' 'op://<vault>/<item>/<field>'
  ```

  Once the source is in `pvebakery.yaml`, [`pvebakery secret-source test`](config.md#secretssources) checks a ref
  through pvebakery itself.
- **Rotating the token:** make a new token, write it with the same commands (they replace the file once the new token is
  all there), run `pvebakery-op-check` again, then revoke the old token in 1Password. If a node may have been
  compromised, revoke the token first, then rotate the secrets in its vaults.
- **CLI:** `op` version 2 on every node that can be the runner, from 1Password's apt repository
  ([get started](https://developer.1password.com/docs/cli/get-started/)). It runs as root: follow every step there,
  including the signing key and the debsig policy, so apt and dpkg check each package's signature.
- **Current value:** the wrapper runs `op --cache=false read --no-newline`.
- **Rate limits:** service accounts have hourly and daily request limits, which depend on the plan. A run reads each
  ref once, but the scheduled timer runs twice a day, builds refresh guests too, and the rotation check adds a read a
  day: budget for a few reads per ref per day.
- **Errors:** `op` exits 1 for everything. The wrapper exits 75 when stderr mentions a rate limit, too many requests,
  a timeout, a refused or reset connection, a name that doesn't resolve, or a 5xx status, leaving out the quoted
  vault and item names op's messages repeat.
- **Settings,** in the source's `env` when the defaults don't fit: `PVEBAKERY_OP_TOKEN_FILE` (default
  `/etc/pve/priv/pvebakery/sources/op-token`; `env` takes a name with `TOKEN` in it only because its value is a path)
  and `PVEBAKERY_OP_CLI` (default `op`, found on the source's `PATH`).

## AWS Secrets Manager and Parameter Store

One wrapper serves both services, and any number of accounts: its first argument picks the service, and the options
between it and the ref go to the `aws` CLI as they are.

```yaml
secrets:
  sources:
    aws-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws, secretsmanager, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}
    ssm-prod:
      type: command
      argv: [/usr/local/sbin/pvebakery-aws, ssm, --region, eu-west-1, --profile, pvebakery, "{ref}"]
      env: {AWS_CONFIG_FILE: /etc/pve/priv/pvebakery/sources/aws/config}
```

- **Ref:** a secret's name or ARN, or a parameter's name (`/app/prod/db-password`), then optionally `#<json key>` to
  take one key of a JSON value (a Secrets Manager key/value secret, say). A key whose value isn't a string gives its
  JSON (`5432`). A SecureString parameter is decrypted. `/aws/reference/secretsmanager/<name>` reads a Secrets
  Manager secret through Parameter Store.
- **Machine identity:**
  [IAM Roles Anywhere](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/introduction.html): an X.509 certificate and key, so there's no long-lived access key. The AWS config file and the certificate sit in
  `/etc/pve/priv/pvebakery/sources/aws/`, and the source's `env` points the CLI at the file:

  ```ini
  [profile pvebakery]
  credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /etc/pve/priv/pvebakery/sources/aws/node.pem --private-key /etc/pve/priv/pvebakery/sources/aws/node.key --trust-anchor-arn arn:aws:rolesanywhere:eu-west-1:123456789012:trust-anchor/<id> --profile-arn arn:aws:rolesanywhere:eu-west-1:123456789012:profile/<id> --role-arn arn:aws:iam::123456789012:role/pvebakery
  ```

  The role needs only reads, of only the guests' secrets:

  ```json
  {"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
     "Resource": "arn:aws:secretsmanager:eu-west-1:123456789012:secret:pvebakery/*"},
    {"Effect": "Allow", "Action": "ssm:GetParameter",
     "Resource": "arn:aws:ssm:eu-west-1:123456789012:parameter/pvebakery/*"}]}
  ```

  A secret or SecureString encrypted with a customer managed KMS key also needs `kms:Decrypt` on that key, and reading
  a secret through `/aws/reference/secretsmanager/<name>` needs `ssm:GetParameter` on that path as well as
  `secretsmanager:GetSecretValue` on the secret. A missing grant is a permanent failure, as it should be.
- **CLI:** the AWS CLI version 2 and `aws_signing_helper` on every node that can be the runner, from AWS's installers.
  Both run as root, so check what you download: the AWS CLI installer's PGP signature (its install guide's "verify
  the integrity and signature" steps) before running it, and `aws_signing_helper`'s SHA-256 against the one AWS lists
  next to its download.
  The wrapper runs `aws <options> secretsmanager get-secret-value` or `ssm get-parameter --with-decryption`, always
  fresh from AWS.
- **Sizes:** a Secrets Manager secret can be 64 KB, above pvebakery's 60 KiB cap: a larger one is refused, never cut
  short. Parameters are 4 KB (8 KB advanced).
- **Binary secrets** (`SecretBinary`) are refused: the contract is UTF-8 text, so store base64 text and decode it in
  the guest.
- **Errors:** the CLI exits 254 for every service error (throttled, denied and not found alike) and 255 for a
  connection error. A service error is judged by its code alone (`An error occurred (<code>)`): throttling and AWS's
  5xx errors are temporary; access denied, not found and the rest are permanent. Any other failure is temporary when
  it's the network's: the endpoint unreachable, a timeout, or IAM Roles Anywhere's `credential_process` failing to
  reach AWS (`no such host`, `i/o timeout`).
- **Settings:** `PVEBAKERY_AWS_CLI` in the source's `env` names the `aws` binary (default `aws`, found on the
  source's `PATH`).
