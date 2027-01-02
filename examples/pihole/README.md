# pihole (two containers)

[Pi-hole](https://pi-hole.net/), a DNS server that blocks ads and trackers for a whole network, in unprivileged
Debian 13 containers without Docker. One image, launched twice: a copy on each of two nodes, refreshed at different
times, so names still resolve while one is down. A complete tree of its own.

**Not built or launched on a real cluster yet.** `pvebakery check` passes, and how Pi-hole's installer and FTL (its
DNS server) behave here was read from their source at the pinned releases, not seen running. Try it on two spare
addresses before your network depends on it.

OS: Debian 13 (the Proxmox VE standard template); not built on Ubuntu.

| File | What |
|---|---|
| `components/pihole/1.0.0.yml` | Puts the pinned releases of Pi-hole's three parts and a pinned blocklist in place, each checked, then runs Pi-hole's own installer, unpatched, which then installs nothing else but Debian packages. Then makes `/etc/pihole` a link to the data volume's path. Its test phase launches on an empty directory, logs in, tries the `idleCheck` with itself as the other copy, changes a setting, and launches again as a refresh does |
| `recipes/pihole/1.0.0.yml` | `kind: lxc`, parent the Proxmox VE Debian 13 standard template, the versions and checksums, a 4 GiB root disk |
| `infrastructure/default.yml` | As in `hello`. Its build instances need HTTPS to `github.com`, `release-assets.githubusercontent.com`, `raw.githubusercontent.com`, `ftl.pi-hole.net` (the installer checks FTL against its checksum there) and `api.github.com` (it looks for newer releases), and its test instances a DNS server that answers for internet names |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/pihole.yml` | Rebuilt when a new parent or a Debian security fix appears, and at least every 30 days |
| `launch-templates/pihole-1.yml` | A `same-identity` container, CT 9093 on `node1`, 192.0.2.93, 1 core, 512 MiB, a 4 GiB data volume, refreshed between 02:00 and 03:00. Disabled until you've written the password |
| `launch-templates/pihole-2.yml` | The second: CT 9094 on `node2`, 192.0.2.94, refreshed between 03:00 and 05:00 |

Beside the component, in `components/pihole/1.0.0/`: `pihole.toml`, the settings a new volume starts with (the launch
adds the upstream DNS servers);
`healthcheck.list`, a list of one made-up name for the health check; `launched.conf`, which keeps Pi-hole from starting
before its launch; `pihole-launch`, the launch command; and `pihole-check`, the health checks and
the `idleCheck`.

## Before you launch

1. Write the web interface's admin password into the secrets directory, one line (both copies use it):

   ```sh
   install -d -m 0700 /etc/pve/priv/pvebakery/secrets
   (umask 077; cat > /etc/pve/priv/pvebakery/secrets/pihole-admin-password)
   ```

   Type or paste the password, then Enter and Ctrl-D: this way it isn't in your shell's history.
2. Set each launch template's `node`, `address`, `gateway` and `mac` to yours, and `enabled: true`. In its `idleCheck`,
   put the *other* copy's address, without the `/24`. (`pvebakery init --example pihole` sets only `node1`; change
   `node2` yourself.)
3. After the first launch, give clients both addresses as their DNS servers, usually in your router's DHCP settings.
   Give them no third one that doesn't block: clients use any of them, in no fixed order.

Then open `http://<the guest's address>/admin`.

- **Clients on other subnets:** Pi-hole answers only its own subnet until you change it, on each copy, under
  Settings → DNS → Interface settings. That box shows only at the web interface's Expert level (the switch at the top of
  its settings pages). If the two copies are on different subnets, they need this too: each one asks the other before a
  refresh.
- **Upstream DNS servers:** the first launch sets them to the ones the container got from its node. Change them under
  Settings → DNS, on each copy.
- **The Proxmox VE nodes, and those upstream servers:** don't point them at these two copies. Pi-hole would be asking
  itself, and its weekly list update needs DNS that works without it.

## The admin password

It is never in the image or in a process's arguments. `pihole-launch` writes it to `/etc/pvebakery/pihole.env`, which
only root can read, and systemd gives it to Pi-hole as the environment variable `FTLCONF_webserver_api_password`,
Pi-hole's own way to set a password from outside. Root and Pi-hole's own user in the guest can read it there; Pi-hole
stores only its hash. Until that file exists the service doesn't start, so the web interface is never open without a
password, and a launch fails if it doesn't ask for one.

The web interface shows the password as set by the environment and can't change it. To change it, change the secret,
then `pvebakery refresh pihole-1` and, once that's done, `pvebakery refresh pihole-2`.

## Where the state lives

Pi-hole keeps everything in `/etc/pihole`: its settings, lists, query log and TLS certificate. A data volume can't be
mounted under `/etc`, so it's mounted on `/var/lib/pihole` and `/etc/pihole` is a link to it.

- **In the build,** the installer runs with a plain `/etc/pihole`. The link replaces it afterwards, because the
  installer's `chown -R` wouldn't follow one. Only the settings file and the lists' database are kept, as the seed for
  a new volume.
- **On an empty volume,** `pihole-launch` copies the seed in, so the first launch blocks names at once.
- **On a volume with state,** it copies nothing, and brings the lists' database up to the new release's schema.

The volume isn't in Proxmox VE's own backups unless the launch template sets
[`dataVolume.backup: true`](../../docs/tree.md#backups-of-a-data-volume). Export a Teleporter file now and then:
Settings → Teleporter, on each copy.

Files on the volume are owned by number, so the component makes the `pihole` user with a fixed UID and GID, 640. If your
parent image already uses 640, the build fails at that step: pick another free number there and in the validate check.

## Two copies

- **They don't sync.** Each has its own settings, lists and query log: a name you allow on one is still blocked on the
  other. Change both, or export a Teleporter file from one and import it on the other.
- **Refreshed one after the other.** pvebakery refreshes one guest at a time, and goes on to the next only once this one
  is healthy or its old root filesystem is back.
- **Only while the other copy works.** Before a refresh stops a copy, its `idleCheck` asks the other one for a normal
  name and a blocked one. If either answer is wrong or missing, the refresh waits for the next night. So when one copy
  is down, or its old root filesystem couldn't be put back, the one that's left keeps running.
- **Only while this copy works too.** It must resolve and block names itself, and not be updating its lists. An internet
  outage would otherwise fail the new image's health check, and pvebakery wouldn't try that image again by itself. (An
  outage that has only just begun can slip through: Pi-hole still answers from its cache for up to an hour or so.)
- **When a refresh keeps waiting,** pvebakery sends a warning a day from the seventh night on, and never forces it. Put
  the broken copy right first: while one runs but doesn't answer, neither is refreshed. To refresh a copy whose own DNS
  is broken, or the only one you run, use `pvebakery refresh --force pihole-1` (or `pihole-2`), which skips the check.
  A first launch isn't asked, nor is a copy that's stopped.
- **The windows set the order.** The daily timer runs at 02:15 and 03:00, each up to 5 minutes late. `pihole-1`'s
  window opens at 02:00 and `pihole-2`'s at 03:00, when the first one closes. On a night with a new image:
  - Its build starts with the first run and refreshes `pihole-1` when it's done. `pihole-2` follows from 03:00.
  - A build that ends after 03:00 (several builds in one night wait for each other) refreshes `pihole-2` first.
    `pihole-1` gets the image the next night.
  - A run still going at 03:00 can do both, one straight after the other.
- **Each copy tries a new image for itself.** One that fails its health check on the first is still tried on the second,
  which is put back too. The two outages don't overlap.
- **If you move the windows,** keep one of the timer's runs inside each. The timer goes by the node's clock and the
  windows by the site config's `timezone`, if you set one: they must agree.
- **A refresh by name ignores the window,** but not the `idleCheck`. Do one, check it, then do the other.
- **`ha` and `replicate` are off:** the second copy is what covers a node that's down.

## Blocklists

The image holds [StevenBlack's hosts list](https://github.com/StevenBlack/hosts) at a pinned commit, used from the file
`/usr/local/share/pihole/stevenblack.hosts`. So a build is repeatable, but the list is only as new as the recipe. An
image with a newer one takes effect at Pi-hole's weekly list update, or when you run `pihole -g` in the guest.
The update is on Sunday between 03:00 and 05:00 by the guest's own clock, which may not be your local time (`date` in
the guest shows it). The minute is picked in the build, so both copies update their lists at the same time.

To follow the list as it changes instead, replace it in the web interface (Lists) with
`https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts`, on each copy. Pi-hole then downloads it each week,
unchecked, as a normal install does. Lists you add yourself work the same way.

Keep the other list, `healthcheck.list`: the health check looks up its one name, `pihole-blocked.example.com`, and
expects `0.0.0.0`. Without the list, with blocking turned off, or with a blocking mode other than the default, on
either copy, scheduled refreshes of both wait. Forcing the copy with the problem fails its health check, and its old root
filesystem is put back.

## What's missing

The Network page shows no hardware vendors: the installer fetches that database (`macvendor.db`) only along with FTL,
and there's no pinned release of it.

## Updates

Pi-hole updates by a new recipe version, never with `pihole -up` in the guest: the next refresh would undo it. The web
interface still says when a release is out (within a day of a launch: a daily job looks). For one:

1. Read the release notes, then export a Teleporter file from each copy. A new release may change the databases on the
   data volume. If its health check fails, the old root filesystem comes back by itself, but the volume is never
   rolled back.
2. Copy `recipes/pihole/1.0.0.yml` to the next version with the new values, and point the pipeline at it:

   | Parameter | Where from |
   |---|---|
   | `coreVersion`, `webVersion`, `ftlVersion` | The latest releases of [pi-hole](https://github.com/pi-hole/pi-hole/releases), [web](https://github.com/pi-hole/web/releases) and [FTL](https://github.com/pi-hole/FTL/releases) |
   | `coreCommit`, `webCommit` | `git ls-remote https://github.com/pi-hole/pi-hole 'v6.7*'` (and `web`): the `^{}` line if there is one, which is the commit an annotated tag names |
   | `ftlSha256` | The digest GitHub shows beside `pihole-FTL-amd64` on the release page |
   | `blocklistCommit` | `git ls-remote https://github.com/StevenBlack/hosts '3.16.138^{}'` |
   | `blocklistSha256` | `sha256sum` of that commit's `hosts` file |

3. Check that the new installer still works the way the component relies on (its header says how). If it fetched
   anything else after all, the build stops: the pins are checked again after it runs.

Debian updates come with every rebuild, by themselves.

The paths under `/etc/pvebakery` (`pihole-launch`, `launched.conf`, the component) are the site config's
`guest.config_dir` default, and the component's `/tmp/pvebakery-components/pihole/` paths are `naming.component_dir`'s:
a site that changes either edits those lines too.

## Minimum requirements

Not measured yet: what this tree sets. Pi-hole asks for 512 MB of memory and 2 GB of free space, 4 GB recommended.

| What | |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 4 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (18 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | The build and test instances' root filesystems, and on each guest's node its 4 GiB root filesystem (plus the previous one, kept for rollback) and 4 GiB data volume |
| Each guest (`launch-templates/pihole-1.yml`, `pihole-2.yml`) | 1 core, 512 MiB, a 4 GiB data volume |
