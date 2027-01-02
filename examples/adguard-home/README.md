# adguard-home (container)

[AdGuard Home](https://github.com/AdguardTeam/AdGuardHome), a DNS server that blocks ads and trackers for a whole
network, as an unprivileged Debian 13 container: built from a pinned release, launched with a password already set, and
kept on the same identity across refreshes. One copy, which HA restarts on another node if its own fails. A complete
tree of its own.

OS: Debian 13 (the Proxmox VE standard template); not built on Ubuntu.

> **Not built or run on a real cluster yet.** `pvebakery check` passes on this tree, but no image has been built from
> it, and the launch, a refresh, an HA restart and the steps under [Updates](#updates) haven't been tried. What this
> page says of AdGuard Home comes from the source and changelog of release 1.0.3.

| File | What |
|---|---|
| `components/adguard-home/1.0.0.yml` | Downloads the release the recipe pins, checks the archive's sha256 before unpacking it into `/opt/AdGuardHome`, makes the user `adguardhome` with a fixed UID and GID (640) and installs the unit and scripts below. Its test phase shows that the service stays down without a configuration, then launches it and checks that it resolves, blocks and asks for the password, that the setup wizard isn't there and that the updater is off |
| `recipes/adguard-home/1.0.0.yml` | `kind: lxc`, parent the Proxmox VE Debian 13 standard template, AdGuard Home 1.0.3 and its archive's sha256, a 2 GiB root disk; names the secret a launch needs (`expectsSecrets`) |
| `infrastructure/default.yml` | As in `hello`. Its build and test instances need HTTPS to `github.com` and `release-assets.githubusercontent.com` (the release). The test instance, and the guest until you choose other upstream servers, need HTTPS to `cloudflare-dns.com`, AdGuard Home's default upstream, and DNS (port 53) to Cloudflare's public resolvers, through which it finds that name. The default blocklist comes over HTTPS from `adguardteam.github.io` |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/adguard-home.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/adguard-home.yml` | A `same-identity` container, CT 9095, 1 core, 512 MiB, no swap, at a static address; a 4 GiB data volume on `/var/lib/adguardhome`; HA and replication on; refreshed between 03:00 and 05:00. Disabled until you've written the password hash |

Beside the component, in `components/adguard-home/1.0.0/`: `AdGuardHome.yaml`, the starting configuration;
`adguard-home.service`, the unit; `adguard-home-launch`, the launch command; `adguard-home-check`, the health check.

## First launch

1. Make a bcrypt hash of the admin's password, on any machine with `htpasswd` (Debian: `apache2-utils`). It asks for
   the password twice:

   ```sh
   htpasswd -nB -C 10 admin | cut -d: -f2 > adguard-home-admin-hash
   ```

2. Put the file in the secrets directory, on a node:

   ```sh
   install -d -m 0700 /etc/pve/priv/pvebakery/secrets
   install -m 0600 ./adguard-home-admin-hash /etc/pve/priv/pvebakery/secrets/adguard-home-admin-hash
   ```

3. In the launch template, set `node`, `vmids` and `network` to yours, and `enabled: true`.
4. Once it has launched, log in at `http://192.0.2.95` (your address) as `admin`, and point your DHCP server's DNS
   setting at that address.

**The setup wizard never runs.** AdGuard Home shows it, to whoever connects first, when it starts without a
configuration file. Here the unit doesn't start without one. The first launch writes one, with your hash in it, and
only then starts the service.

That file, `/var/lib/adguardhome/AdGuardHome.yaml` on the data volume, is then yours: change settings in the web
interface, and no later launch or refresh touches it. The secret is used only that once, so changing it later does
nothing (`secretRotation: manual`), but keep its file: every refresh reads it, and fails without it.

To change the password, on the guest's node: `pct exec 9095 -- systemctl stop adguard-home`, replace the hash under
`users:` in the file, and start the service again. Stop it first, since AdGuard Home rewrites the file from memory.

The web interface is plain HTTP, so the password crosses your network unencrypted: use a password you use nowhere else,
or give AdGuard Home a certificate (Settings, Encryption settings).

## One copy

**DNS is down during a refresh, and while HA restarts the guest on another node**, a few minutes for a node failure.
Not measured. A refresh comes with every rebuild, so at least about monthly. Give clients a second resolver. Most use
it whenever they like, not only when the first is down, so a public one lets some ads through. Don't make this guest
the Proxmox VE nodes' only resolver either: pvebakery needs names to resolve.

`ha: true` needs a Proxmox VE cluster with quorum, and `replicate: true`, which copies the root filesystem and the data
volume to every other online node, every 15 minutes by default: the same ZFS storage (`storage.disk`) must exist on
each. After a node failure the guest comes back as of the last copy, so up to that much of the query log, statistics
and any settings changed since is lost. On a single node, set both to `false`.

DHCP isn't set up: the service may open low ports, and has no other privilege. Leave DHCP to your router.

## The health check

A launch or refresh passes once the data volume is mounted, `example.com` resolves, and `pvebakery-blocked.test`, which
a rule in the starting configuration blocks, is answered `0.0.0.0`. It asks from inside the guest, at 127.0.0.1 port 53.
If it fails, the refresh puts the old root filesystem back. So keep these as they are, or change `adguard-home-check`
in a new component version:

- the rule `||pvebakery-blocked.test^` in Filters, Custom filtering rules
- the default blocking mode, and protection on
- plain DNS on, on all interfaces, and 127.0.0.1 allowed if you list allowed clients

It also needs the upstream servers to answer, so a refresh during an internet outage fails and is put back.

## Updates

The built-in updater is off (`--no-check-update`), because a refresh would replace whatever it installed; the program
belongs to root, so the service couldn't replace it anyway. Debian is updated with every rebuild. For a new AdGuard
Home release:

1. Copy `recipes/adguard-home/1.0.0.yml` to the next version, with the release's `version` and the `sha256` of
   `AdGuardHome_linux_amd64.tar.gz` from its `checksums.txt`, and point the pipeline at it.
2. **Copy the configuration before the refresh**, on the guest's node:

   ```sh
   pct exec 9095 -- cp -p /var/lib/adguardhome/AdGuardHome.yaml /var/lib/adguardhome/AdGuardHome.yaml.before
   ```

3. Once the image is built, `pvebakery refresh adguard-home` moves the guest while you're there to see it. Otherwise the
   refresh window does it that night. Settings changed after the copy aren't in it, so take it again if you change any.

**Why the copy:** the file has a schema version (35 in 1.0.3). A release with a newer one converts the file at its first
start, and an older release then refuses it: it exits with `unknown current schema version`. The data volume isn't
rolled back with the root filesystem, so if such a refresh fails, the old release comes back and can't start, and
**DNS stays down until you put the copy back**:

```sh
pct exec 9095 -- systemctl stop adguard-home
pct exec 9095 -- cp -p /var/lib/adguardhome/AdGuardHome.yaml.before /var/lib/adguardhome/AdGuardHome.yaml
pct exec 9095 -- systemctl start adguard-home
```

AdGuard Home's changelog usually says when the schema version changes, but not every time, so always take the copy. For
the same reason, pin releases here rather than following them with a `github-release` source, which would convert the
file on a night nobody chose.

The data volume isn't in Proxmox VE's backups of the guest unless the launch template sets
[`dataVolume.backup: true`](../../docs/tree.md#backups-of-a-data-volume), and replication copies mistakes too: keep a
copy of the configuration elsewhere. It holds the password hash.

The paths under `/etc/pvebakery` are the site config's `guest.config_dir` default, and the component's
`/tmp/pvebakery-components/adguard-home/` paths are `naming.component_dir`'s: a site that changes either edits those
lines too. The fixed UID is for the data volume's files, which are owned by number: every image must give the user the
same one.

## Minimum requirements

Not measured yet: what this tree sets.

| What | Size |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 2 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (14 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | The build and test instances' root filesystems, and the guest's 2 GiB root filesystem (plus the previous one, kept for rollback) and 4 GiB data volume, with a replica on every other node |
| Guest (`launch-templates/adguard-home.yml`) | 1 core, 512 MiB, no swap, a 4 GiB data volume; more memory for many large blocklists |
