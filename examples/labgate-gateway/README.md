# labgate-gateway (container)

[labgate](https://github.com/sethkor/labgate), a small API gateway for homelab devices behind restricted SSH, as an
unprivileged Debian 13 container whose device keys (the API keys and tokens it calls your devices with) come from a
secret source, such as a password manager, instead of being typed in one at a time. pvebakery reads the keys at every
launch and refresh and hands them to the gateway, which checks each changed key against its device before using it.
A complete tree of its own.

OS: Debian 13 (the Proxmox VE standard template); not built on Ubuntu.

The [labgate](../labgate/) example is the same gateway with its device keys set by hand; this one adds the key
delivery. It needs `labgate-api --import-keys`, which 0.2.2 and older don't have: the recipe follows labgate's
releases, and the build's test phase fails on one without it. No release has it yet (December 2026), so the pipeline
ships with `enabled: false`: set it to `true` once labgate has a release after 0.2.2.

| File | What |
|---|---|
| `components/labgate-gateway/1.0.0.yml` | Downloads the release the recipe resolved, checks the tarball's sha256 before unpacking it into `/opt/labgate`, makes the gateway user `labgate` with a fixed UID and GID (640), and runs its `install.sh --no-auto-updates` with the `labgate.yaml` beside it; links sshd's key file for the gateway user to the launch's copy and installs `labgate-launch`. Its test phase also checks that the release has `--import-keys` |
| `recipes/labgate-gateway/1.0.0.yml` | `kind: lxc`, parent the Proxmox VE Debian 13 standard template, labgate's latest release and its sha256 from the `labgate` source, a 2 GiB root disk |
| `infrastructure/default.yml` | As in `hello`. Its build instances need HTTPS to `github.com` and `release-assets.githubusercontent.com` (the release tarball), and the runner node to `api.github.com` (to find the latest release) |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/labgate-gateway.yml` | Rebuilt when labgate has a new release, when a new parent or a Debian security fix appears, and at least every 30 days. Off until labgate has a release with `--import-keys` |
| `launch-templates/labgate-gateway.yml` | A `same-identity` container, CT 9062, 1 core, 256 MiB, no swap; the callers' keys as a file; the device keys as `secrets`, from files by default, with 1Password as the commented alternative; `secretRotation: auto` in a 03:00-04:00 `refreshWindow`; the gateway user's config directory on a data volume; its SSH host key kept; the launch hook. Disabled until you've put your keys in |
| `launch-hooks/labgate-gateway.sh` | Runs `labgate-launch` in the container, then imports the delivered device keys with `labgate-api --import-keys` |

Beside the component, in `components/labgate-gateway/1.0.0/`: `labgate.yaml`, the gateway's config (put your
targets in it: every setting is in the release's `packaging/config/labgate.yaml.example`), and `labgate-launch`.

The site config needs the `labgate` source, as [`examples/pvebakery.yaml`](../pvebakery.yaml) has it:

```yaml
sources:
  labgate:
    type: github-release
    repo: sethkor/labgate
    asset: labgate-v{version}.tar.gz
```

## How the keys flow

```mermaid
flowchart LR
  src["Secret source<br/>(files in secrets.dir, or 1Password)"] -->|"read at each launch<br/>and refresh"| pb["pvebakery<br/>(on the runner node)"]
  pb -->|"one file per key"| dir["/etc/pvebakery/secrets<br/>in the new root filesystem"]
  dir -->|"launch hook:<br/>labgate-api --import-keys"| env["secrets.env<br/>on the data volume"]
```

1. **The source.** Each entry in the launch template's `secrets` is one key, `as:` its name in labgate. A target's
   keys start with its name in `labgate.yaml`: `UNIFI_NETWORK_API_KEY` for `unifi-network`, `HOME_ASSISTANT_TOKEN`
   for `home-assistant`. By default each comes from a file in the site's `secrets.dir`, as root on any node:

   ```sh
   install -d -m 0700 /etc/pve/priv/pvebakery/secrets/labgate-gateway
   ( umask 077; printf '%s' '<the key>' > /etc/pve/priv/pvebakery/secrets/labgate-gateway/unifi-network-api-key )
   ```

   For 1Password instead, set up the `op` source ([docs/secret-sources.md](../../docs/secret-sources.md#1password))
   and use the template's commented `{source: op, …}` lines, with your vault, item and field IDs.
2. **pvebakery** reads every key before it touches the container, and writes each into the new root filesystem as
   `/etc/pvebakery/secrets/<KEY>` (root, 0600).
3. **The launch hook** runs on the node once the container has started. It first runs `labgate-launch` inside it,
   which checks the callers' keys and gets the gateway user's config directory on the data volume ready, then runs
   the import as root with the gateway user's `HOME`:

   ```sh
   HOME=/var/lib/labgate labgate-api --import-keys /etc/pvebakery/secrets
   ```

   It skips the import when no keys were delivered.
4. **The import** ([labgate's docs/admin-keys.md, "Keys from a secret
   source"](https://github.com/sethkor/labgate/blob/main/docs/admin-keys.md#keys-from-a-secret-source)) takes all
   the keys or none, writes the changed ones into a copy of `secrets.env`, tests each device whose key changed with
   that copy, and only then puts it in place on the data volume. It removes the delivered files, and records their
   names in `/etc/labgate/source-keys`: `setkey` and `delkey` then refuse those keys, since the source owns them. Any
   exit but 0 fails the hook, and with it the launch or refresh.

The import takes every file in the secrets directory, and refuses all of them if one isn't a key, so list only device
keys in `secrets`. That is why the callers' keys (public keys, not secrets) are a `files` entry instead:
`/etc/pvebakery/labgate-callers`, which `labgate-launch` checks with labgate's own `install.sh --check-keys` before
copying it to the file sshd reads. pvebakery rewrites `files` in a running container when the template changes, but
sshd doesn't read that copy: a change reaches it only through the check, at the next refresh. Slack webhooks (secrets,
but not keys) aren't in this example for the same reason; see the [labgate](../labgate/) example for them.

Taking a key out of `secrets` stops delivering it, but leaves its value in `secrets.env`: the import never removes a
key. Once a refresh has run without it, it's off the `source-keys` list, so remove it with `ssh -t
labgate@labgate-gateway.example.com delkey <KEY>` (or set it by hand with `setkey`).

Only the config directory, `/var/lib/labgate/.config/labgate`, is on the data volume. labgate's state directory,
`/var/lib/labgate/.local/state/labgate` (what it keeps between calls, Slack's spool among it), is on the root
filesystem, so every refresh, a rotation included, starts it afresh.

Keys you don't deliver work as before: set them with `ssh -t labgate@labgate-gateway.example.com setkey <KEY>` from
your admin key (the gateway's DNS name, or its IP address, such as 192.0.2.62).

## When the source is down

pvebakery reads every key before it changes anything. If the source can't be reached (1Password down, a rate limit, a
missing file), the refresh fails before the container is stopped: the running gateway keeps the keys it has, with no
expiry, and the daily run tries again. A device that doesn't answer the import's test fails the refresh after the swap
instead: pvebakery puts the old root filesystem back, and `secrets.env` is unchanged. Try again once the device is
back (`pvebakery refresh labgate-gateway`). A refresh that fails later, after the import succeeded (its health
check, say), also puts the old root filesystem back, but `secrets.env` keeps the new keys, which passed their tests:
only `/etc/labgate/source-keys`, on the old root filesystem, still lists the names that root filesystem was given.

## Rotating a key

Change it in the source, then refresh:

1. Make the new key on the device, keeping the old one working.
2. Put the new key in the source (the file, or the 1Password field).
3. `pvebakery refresh labgate-gateway` applies it now, a swap onto the same image (about a minute of downtime). Or
   leave it: with `secretRotation: auto`, the daily check sees the change and refreshes the gateway in its next
   `refreshWindow`, 03:00 to 04:00.
4. Check the gateway (`ssh -t labgate@labgate-gateway.example.com check` from your admin key) and that
   `pvebakery secrets status labgate-gateway` says `current`, then revoke the old key on the device.

## What 1Password costs in requests

With refs by IDs, `op://<vault id>/<item id>/<field id>`, each read is about one request against the service
account's hourly and daily limits (by names, about three). pvebakery reads every key once per launch or refresh, and
once a day for the rotation check. With this template's two keys that's about 2 requests a day, plus 2 more each
time the gateway is refreshed (a new image, a rotation, or a refresh by name): budget a few per key per day. The
`username` and `credential` of one item are two refs, so two requests.

## What else is not in the image

No key of any kind is baked in, and a test instance gets none. The record the import writes,
`/etc/labgate/source-keys`, is outside `guest.config_dir`, so every integrity audit reports it as added since the
build. The paths under `/etc/pvebakery` (`labgate-launch`, the hook, the component's link and checks, the launch
template's file and health check) are the site config's `guest.config_dir` default: a site that sets it changes them
with it. The component's `/tmp/pvebakery-components/labgate-gateway/` paths are `naming.component_dir`'s default,
hard-coded the same way.

The gateway user's UID is fixed at 640 for the same reason as in the [labgate](../labgate/README.md#the-gateway-users-uid)
example: the data volume's files are owned by number, so every image must agree.

## Minimum requirements

Not measured yet: what this tree sets, and what labgate's own `create-lxc.sh` uses.

| What | |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped; not measured lower |
| Root disk (`rootDiskGiB`) | 2 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (14 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less |
| Disk storage (`storage.disk`) | The build and test instances' root filesystems and the guest's root filesystem and 1 GiB data volume |
| Guest (`launch-templates/labgate-gateway.yml`) | 1 core, 256 MiB, no swap, a 1 GiB data volume; root disk the recipe's 2 GiB |
