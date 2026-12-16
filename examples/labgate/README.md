# labgate (container)

[labgate](https://github.com/sethkor/labgate), a small API gateway for homelab devices behind restricted SSH, as an
unprivileged Debian 13 container image: built from a pinned labgate release with labgate's own `install.sh`, then
launched with its callers' keys and kept on the same identity across refreshes. A complete tree of its own.

OS: Debian 13 (the Proxmox VE standard template); not built on Ubuntu.

| File | What |
|---|---|
| `components/labgate/1.0.0.yml` | Downloads the release the recipe pins, checks the tarball's sha256 before unpacking it into `/opt/labgate`, makes the gateway user `labgate` with a fixed UID and GID (640), and runs its `install.sh --no-auto-updates` with the `labgate.yaml` beside it; links sshd's key file for the gateway user to the launch's copy and installs `labgate-launch`. Its validate and test phases check the install with no device and no keys: the version, the config, sshd's settings, and `help --json` through the forced command, as a caller's key would run it |
| `recipes/labgate/1.0.0.yml` | `kind: lxc`, parent the Proxmox VE Debian 13 standard template, labgate 0.1.0 and its tarball's sha256, a 2 GiB root disk (labgate's `create-lxc.sh` size) |
| `infrastructure/default.yml` | As in `hello`. Its build instances need HTTPS to `github.com` and `release-assets.githubusercontent.com` (the release tarball) |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/labgate.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/labgate.yml` | A `same-identity` container, CT 9061, 1 core, 256 MiB, no swap; the callers' keys from a secret, checked at every launch and refresh; the gateway user's home on a data volume; its SSH host key kept. Disabled until you've written the keys |

Beside the component, in `components/labgate/1.0.0/`: `labgate.yaml`, the gateway's config (put your targets in
it: every setting is in the release's `packaging/config/labgate.yaml.example`), and `labgate-launch`, the launch
command.

## What is not in the image

No key of any kind is baked in, and a test instance gets none, so it can reach no device:

- **The callers' `authorized_keys`** (one line per caller, each with `restrict`, its role and `from=` its address:
  labgate's `packaging/config/authorized_keys.example`) are a pvebakery secret, `labgate-authorized-keys`, in the
  secrets directory:

  ```sh
  install -d -m 0700 /etc/pve/priv/pvebakery/secrets
  install -m 0600 ./authorized_keys /etc/pve/priv/pvebakery/secrets/labgate-authorized-keys
  ```

  Then set `enabled: true` in the launch template. At every launch and refresh, `labgate-launch` checks them with labgate's `install.sh --check-keys` (a bad key
  fails the launch) and copies them to `/etc/pvebakery/labgate-authorized-keys`, which
  `/etc/ssh/authorized_keys/labgate` links to. That file is in the guest's config directory, which the integrity
  baseline skips, so it isn't drift. To change the keys, change the secret: the daily run posts that it changed
  (`secretRotation`'s `notify`), and `pvebakery refresh labgate` puts the new ones in.
- **Device keys** live in the gateway user's secrets file, `/var/lib/labgate/.config/labgate/secrets.env`, on the
  data volume, so they survive every refresh. Set each one from your admin key, `ssh -t labgate@labgate.example.com
  setkey UNIFI_NETWORK_API_KEY` (or the guest's address, such as 192.0.2.61), or fetch them at boot from a secrets
  manager with labgate's `secret-refs` file (labgate's `docs/design.md`, "Plug in any secret manager"); the file
  holds references, not secrets, so it can go in the image as a component file, like `labgate.yaml`.
- **Slack webhooks** (optional): add the secrets `labgate-slack-webhook` and, for the routine channel,
  `labgate-slack-webhook-routine` to the launch template's `secrets`, and set `notify: slack` in `labgate.yaml`.
  `labgate-launch` installs them into `/etc/labgate`, where labgate reads them; every integrity audit then reports
  those files as added since the build.

The paths under `/etc/pvebakery` (`labgate-launch`, the component's link and checks, the launch template's health
check) are the site config's `guest.config_dir` default: a site that sets it changes them with it. The component's
`/tmp/pvebakery-components/labgate/` paths (its `labgate.yaml` and `labgate-launch`) are `naming.component_dir`'s
default, hard-coded the same way: a site that changes that setting edits those lines too.

## The gateway user's UID

The data volume's files belong to the gateway user by number, so every image must give it the same one: a refresh
whose new image fails its health check swaps the old image back and re-runs only the launch hook, and that image's
user must still own its home. The component makes the user and its group, `labgate`, with UID and GID 640 before
labgate's `install.sh` runs, which then finds the user and keeps it. 640 is mid-way through Debian's and Ubuntu's
system range (100 to 999), where nothing is static: `adduser --system` counts up from 100 and `useradd --system` down
from 999. If your parent image already uses 640, the build fails at that step: pick another free number in the
component (its `User` step and its validate check). `labgate-launch` still gives everything under the home to the
user at every launch, for a volume an image with another UID made.

## A new labgate release

The recipe pins the release: for a new one, make a recipe version with its `version` and the tarball's sha256 from
its `SHA256SUMS` (and check its provenance first, as labgate's README shows), and point the pipeline at it. To
follow releases instead, define a source in the site config,

```yaml
sources:
  labgate:
    type: github-release
    repo: sethkor/labgate
    asset: labgate-v{version}.tar.gz
```

and use `version: {resolve: labgate}` and `sha256: {resolve: labgate, field: sha256}` in the recipe, as the
`github-actions-runner` example does: a new release then makes the pipeline due.

## Minimum requirements

Not measured yet: what this tree sets, and what labgate's own `create-lxc.sh` uses.

| What | |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped; not measured lower |
| Root disk (`rootDiskGiB`) | 2 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (14 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less |
| Disk storage (`storage.disk`) | The build and test instances' root filesystems and the guest's root filesystem and 1 GiB data volume |
| Guest (`launch-templates/labgate.yml`) | 1 core, 256 MiB, no swap, a 1 GiB data volume; root disk the recipe's 2 GiB |
