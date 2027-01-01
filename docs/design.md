# Design

pvebakery reproduces EC2 Image Builder's model on a Proxmox VE cluster: a declarative tree of components, recipes and
pipelines; a builder that makes and tests images; a distributor that puts them on every node; and a refresher that
replaces running guests with them. This page says how it works and why. What it trusts and defends against is in
[threat-model.md](threat-model.md); the site config is in [config.md](config.md); every key of the tree is in
[tree.md](tree.md).

## The parts

```mermaid
flowchart LR
  T["tree (git)"] --> C["check"]
  S["dependency sources"] --> D["daily run<br/>resolve, plan"]
  C --> D
  D -->|"due"| B["build<br/>(build instance)"]
  B --> X["test<br/>(fresh instance from the export)"]
  X -->|"passed"| P["publish<br/>image + manifest + baseline"]
  P --> DI["distribute<br/>every node, keep newest N,<br/>pruned ones to the bin"]
  DI --> R["refresh guests<br/>(launch templates)"]
  D -->|"in its window"| R
  B & X & R -.->|"info / alert"| N["notify"]
```

Everything runs on the cluster's own nodes, as root, from one Python 3 program (`pvebakery`) with PyYAML as its only
dependency. There is no controller VM and no database: state lives in the cluster filesystem, so any node can do the
work, and one at a time does (the **runner**, below). `install.sh` puts the same release on every node and writes
the systemd units; the daily timer starts everything else.

## The tree

The tree is a directory, normally a git checkout, with one subdirectory per kind of document. Each key of each
document is in [tree.md](tree.md); the examples in [examples/](../examples/) are complete, checked trees.

```mermaid
flowchart LR
  CO["component<br/>name/x.y.z"] -->|"listed, with parameters"| RE["recipe<br/>name/x.y.z"]
  RE -->|"one pipeline per recipe"| PI["pipeline"]
  IN["infrastructure"] --> PI
  DS["distribution"] --> PI
  RE -->|"its newest image"| LT["launch template<br/>(a guest)"]
  LH["launch hook"] -.-> LT
```

| Directory | Document | What it says |
|---|---|---|
| `components/<name>/<x.y.z>.yml` | Component | AWSTOE format: phases `build`, `validate` and `test`, `{{ param }}` placeholders, and an optional sibling directory `<x.y.z>/` of files uploaded into the build instance |
| `recipes/<name>/<x.y.z>.yml` | Recipe | `kind: vm` or `lxc`, the parent, its components in order with their parameters, the root disk size and an optional `baselineSkip`. A parameter may be `{resolve: <source>}`, filled in at build time |
| `infrastructure/<name>.yml` | Infrastructure | Where and how build and test instances run: the build node rule, cores, memory, the VMID range, the network, `terminateOnFailure` |
| `distribution/<name>.yml` | Distribution | How many images every node keeps (`lifecycle.keep`), unless a pipeline sets its own |
| `pipelines/<name>.yml` | Pipeline | The recipe, infrastructure and distribution, when it's due (`schedule`), `enabled`, its own `lifecycle.keep` and test-only secrets |
| `launch-templates/<guest>.yml` | Launch template | A guest: VMIDs, node, size, network, secrets and files, health check, HA, replication, refresh strategy and window |
| `launch-hooks/<name>.sh` | Launch hook | A script run as root on the node for a same-identity container (below) |

**Versions are immutable.** A component or recipe version, once built, is never edited: a change is a new version.
This keeps every image's manifest true.

**`pvebakery check`** validates the whole tree: every document against its schema (unknown keys are refused, naming
the file), every cross-reference (a recipe's components and versions exist, a pipeline's recipe and configurations
exist, each recipe has at most one pipeline, every guest VMID is unique and outside every build range, a launch
template supplies every secret its recipe version's `expectsSecrets` names), and the component scripts' parameters.
Like a linter, it reports every problem it finds in one run, one line each naming the file: every removed key,
every unknown key in a document (at its top level, in its mappings such as a pipeline's
`schedule` or a `network`, and deeper in, such as a component's step or a list's entries), and each document's first
other problem (which ends that document's check; a missing top-level key ends it before the keys deeper in are
looked at; a document that refers to one that failed isn't checked further, rather than told it doesn't exist). A
file or directory that can't be read (a dangling symlink, say) is one of those problems too.
Run it in your tree's CI; the commands that build or refresh run it first and stop on any error.

## Dependency sources

A source is somewhere a version is resolved from:

- **parents** (built in): for VMs, Debian 13's cloud image, from its index with `SHA512SUMS` over HTTPS (Debian signs
  none), Ubuntu 24.04 LTS's and 26.04 LTS's (`ubuntu-24.04-server-cloudimg`, `ubuntu-26.04-server-cloudimg`), from
  `cloud-images.ubuntu.com` with `SHA256SUMS` over HTTPS and its signature `SHA256SUMS.gpg` checked, cached as a
  `.qcow2` named for its build (Ubuntu names the same qcow2 `.img` in every build's folder, and Proxmox's import
  storage takes its format from the extension), and AlmaLinux 10's GenericCloud image
  (`almalinux-10-genericcloud`), from `repo.almalinux.org`'s flat listing (every build's file side by side, its `-latest`
  alias and `ext4` variant never taken) with the one `CHECKSUM` (sha256) over HTTPS and its signature `CHECKSUM.asc`
  checked, and Rocky Linux 10's GenericCloud Base image (`rocky-10-genericcloud`), from `dl.rockylinux.org`'s flat
  listing the same way (its LVM variant and `.latest` aliases never taken), its one `CHECKSUM` in BSD style
  (`SHA256 (<file>) = <digest>`) and signed as `CHECKSUM.asc`; a signed checksum file is used only once `sqv` has
  checked its signature by the key the parent pins (its
  fingerprint in the descriptor, the key in `lib/pvebakery/keys/`), and one that doesn't verify fails the parent,
  keeping what's cached ([threat model](threat-model.md)); and Alpine 3.25's cloud-init image
  (`alpine-3.25-cloudinit`), from `dl-cdn.alpinelinux.org`'s flat listing of 3.25's cloud images (its build the
  release and the image's revision, `3.25.1-x86_64-cloudinit-r0`; the `-metal-` and `-tiny-` variants never taken),
  with a `.sha512` of its own beside each image, a bare digest, and a signature `.asc` over the image itself rather
  than a checksum file: the runner fetches a new build's image and checks it against both before any node downloads
  it (`upstream.verify_signed_image`, from `parents.cache_parent`). Alpine's VM parent tracks 3.25 because 3.24's
  `community`, where the image's cloud-init and the guest agent a build installs come from, reached end of support
  on 2026-11-01; for containers, Proxmox VE's
  `debian-13-standard`, `ubuntu-24.04-standard`, `ubuntu-26.04-standard`, `almalinux-10-default` (the parent
  `almalinux-10-standard`, an xz tarball), `rockylinux-10-default` (the parent `rocky-10-standard`, an xz tarball
  too) and `alpine-3.24-default` (the parent `alpine-3.24-standard`, an xz tarball, still 3.24 as Proxmox has no 3.25
  template yet) templates, from the node's own template index, which `pveam update` fetches and checks
  Proxmox's signature on. Each parent is one
  descriptor in `lib/pvebakery/parentdefs.py` (its recipe kind, its distribution, where its builds are listed, its
  file names, checksum algorithm and, if it's signed, its signature file and pinned key, its security index, its CVE
  scanner, whether its images ship snapd). A later
  parent is added there as a new name for a recipe's `parent`, with no site config to change. Each parent also names
  its package family, and the family's profile (`Family`, in `lib/pvebakery/integrity.py`) holds what depends on the
  package manager rather than the distribution: the upgrade, the seals, the package list, the ownership check, the
  no-updates and test-hold steps, how versions compare and how a security index is read. `deb` (apt and dpkg) is
  Debian's and Ubuntu's: `apt full-upgrade` (the guest agent's restart held back, [below](#build)) and, in a VM, one
  kernel, as rpm's below: their kernel packages are named for the kernel's release, so an upgraded kernel is installed
  beside the parent's; the build instance restarts into the newest and every package of an older kernel is purged
  (every `linux-*` package named for an older kernel's version, such as its `linux-image-*` and Ubuntu's
  `linux-modules-*` and `linux-headers-*`, never a metapackage;
  https://github.com/sethkor/pvebakery/issues/140). `rpm` (dnf and rpm) is AlmaLinux's and Rocky Linux's: `dnf
  upgrade --refresh` (the guest agent last, [below](#build)), `rpm -qa` for the package list and the ownership check,
  rpm's own version order (epoch, then `rpmvercmp` on version and release, `~` and `^` included), dnf-automatic's and
  dnf-makecache's timers and PackageKit's offline update masked, a seal that sets SELinux labels back (`restorecon`,
  below) and, in a
  container, pins the units the build enabled in a preset ([below](#build)), and, in a VM, `kdump.service` masked
  by the seal (`instance.MASK_KDUMP`, after the components, so a component's own kdump is masked too, and a component
  that writes its own `/etc/systemd/system/kdump.service` fails the seal) and `crashkernel=` removed from every
  kernel's command line (through `grubby`, and directly in `GRUB_CMDLINE_LINUX_DEFAULT`, which `grubby` leaves
  alone), so no memory is reserved for it, both unless the recipe sets `keepKdump: true`,
  `cockpit.socket` masked the same way unless the recipe sets `keepCockpit: true` (`instance.MASK_COCKPIT`, so a
  guest doesn't listen on 9090/tcp for Cockpit's web console; [tree.md](tree.md#recipes)), the guest agent's
  allow-list and SELinux domain put back as the package has them if the recipe sets `agentPermissive: false`
  (`instance.AGENT_CONFINED`),
  and one kernel: when the upgrade installs a newer kernel beside the parent's, the build instance restarts into it
  and the parent's kernel packages are removed, so the image doesn't carry a kernel it never boots and the CVE scan doesn't
  count that kernel's fixed CVEs (build log `build-kernel`, `build-old-kernels`); so is every boot loader entry whose
  kernel isn't in `/boot`, such as the parent's, named for the parent's machine-id, which the removal leaves, and the
  step fails if one is still there or none names the running kernel. `apk` (apk-tools, OpenRC and
  BusyBox) is Alpine's (its parents: https://github.com/sethkor/pvebakery/issues/151): Alpine has no bash, which every
  step runs under, so its profile's bootstrap, run by `/bin/sh` in the build instance before anything else (build log
  `build-bootstrap`; it waits for a default route first), installs it; then `apk upgrade`, which also
  adds GNU findutils (the integrity baseline's `find -printf`, which BusyBox's `find` lacks), so both stay in the
  image; apk's installed database (`/lib/apk/db/installed`) for the package list and the ownership check
  (`apk info --who-owns` can't search under a directory and can't tell "not owned" from an error); apk's own version
  order (apk-tools' `version.c`: `_alpha` to `_rc` before the release, `_p` after it, a letter, the `-r` revision);
  `apk-cron` (a daily `apk upgrade`) removed where it's installed; seals with no systemd (BusyBox's syslog files, no
  journal; no machine-id under OpenRC); and, in a VM, a restart when the upgrade replaced the running kernel (apk keeps
  one version of a package, so there's no old kernel to remove). Alpine's security index is its secdb, by origin (the
  aport), each origin's fix given to the binary packages the same release's `APKINDEX` names with it, once the
  `APKINDEX`'s RSA signature verifies against one of Alpine's keys pinned in `integrity.APK_KEYS` (shipped in
  `lib/pvebakery/keys/`), as apk checks it. The cloud-init
  user data starts the agent through systemd or, with no `systemctl`, OpenRC. The snapd purge and a container's
  ssl-cert and snakeoil steps are still deb-only scripts outside it, each a no-op on an rpm or apk image. Each build's
  check of the cached parent uses its upstream's algorithm (sha512 or sha256);
- **security index** (built in, one per parent's distribution release): the security archive's package index, so a
  fix to a package in an image makes its pipeline due: Debian's (`trixie-security` `main`) for both Debian parents,
  Ubuntu's (`main` and `universe`, read as one index: `noble-security` for both Ubuntu 24.04 parents, and
  `resolute-security`, the index `ubuntu-resolute-security`, for both 26.04 ones), and AlmaLinux's
  (`almalinux-security`) for both AlmaLinux parents: BaseOS's and AppStream's `updateinfo`, the advisories dnf itself
  reads, each found through its repository's `repomd.xml` and checked against the sha256 it gives, its security
  advisories' packages read as one index; Rocky Linux's (`rocky-security`, from `dl.rockylinux.org`) the same way for
  both Rocky Linux parents; and Alpine's secdb, one per release (`alpine-3.25-security` for the VM parent,
  `alpine-3.24-security` for the container one: 3.24's `community` gets no fixes since 2026-11-01), `main` and
  `community` read as one index. Each
  pipeline is matched only against its own parent's index. The daily run reads the indexes its enabled pipelines'
  parents use, and records and alerts on each under its own name, as it does sources; one no enabled pipeline uses
  isn't read;
- **apt index** (`type: apt`): a package's newest version in an apt `Packages` index;
- **GitHub release** (`type: github-release`): a repository's latest release and an asset's sha256.

The apt and GitHub sources are the site's, declared by name in the site config's `sources`
([config.md](config.md#sources)), and a recipe names them. The daily run resolves every source; a recipe's
`{resolve: ...}` parameters are filled from the result, and the image's manifest records each value. A source that
can't be reached for longer than `warn.source_down_days` is a warning; a parent whose signed checksum file doesn't
verify by its pinned key is one at once, as "unverified", since it may mean tampering. pvebakery checks what it downloads itself (the
parents); a component downloads a source's artifact, so checking it is the component's job: a `github-release` asset
against the `sha256` field (the runner example does; `check` doesn't require it), an `apt` package by apt with the
repository's key. A recipe can pin a version (`pin`): a newer release then fails the build until the pin is moved.

## Build

A pipeline is due when its recipe or a resolved dependency changed since its last build, when a security fix is out
for a package in its image (`startCondition: dependency-updates-available`; with `expression-match-only` only the
recipe counts), or when its newest image is older than `maxAgeDays`. Only enabled pipelines are considered.

```mermaid
sequenceDiagram
  participant R as runner
  participant N as build node
  participant B as build instance
  participant T as test instance
  R->>N: parent cached? hashed against its index
  R->>N: cloud-init user data (VMs)
  R->>B: create from the parent (tagged, in the infrastructure's VMID range)
  R->>B: apt full-upgrade (a container: restarted, ssl-cert purged), then each component's build and validate
  R->>B: no in-place updates
  R->>B: a container: its snakeoil pair removed and ssl-cert.service ordered early, where it makes each guest's (below)
  R->>B: seal (machine ID, host keys, cloud-init state, /tmp, logs)
  R->>B: integrity baseline of the sealed system
  R->>N: export (zvol to qcow2, or subvolume to tar.zst)
  R->>T: create from the export, not the build instance
  R->>T: test phases, health checks, CVE scan
  T-->>R: passed
  R->>R: publish image, manifest and baseline
```

A build runs on one node, the build node (the infrastructure's `preferredNode` when it's online and has room, else
the runner), in a VMID range of its own, and every build and test instance carries the build tag. That tag is the
only thing pvebakery ever destroys without a launch template naming it. With `jobs.max_builds` above 1, a second build
may go to the runner instead of waiting for the `preferredNode`: that node has no room for it beside the first.

**VM:** `qm create` from the cached parent, with cloud-init user data that pvebakery writes each build (the QEMU guest
agent, and sshd's password login off, which stays in the image). Once the agent runs a command and cloud-init has
finished (its package stage can upgrade the agent, and the agent's package restarts the agent then, stopping whatever
it runs), `apt full-upgrade` (with a `policy-rc.d` for the step that answers "don't" for the agent's unit, so its
package's restart can't stop the step, and needrestart's apt hook off), or `dnf upgrade` on an rpm parent, which
upgrades the agent last, on its own and without its scriptlets, for the same reason. Either way the build instance
keeps the agent it started with until it next boots (the kernel restart after the step, when there is one), and the
image boots the new one (on an apk parent, whose OpenRC restarts nothing on an upgrade, its bootstrap first, then
`apk upgrade`). Then each component's `build` and `validate` phases through the guest agent (its files uploaded as
one archive, checked by sha256 on arrival), a seal, the integrity baseline (below), and an export of the zvol to qcow2.

**No in-place updates:** after the build phases and before the seal, nothing that would update the image by itself is
left (`integrity.no_updates`), unless the recipe sets `keepAutoUpdates: true` ([tree.md](tree.md#recipes)):
`unattended-upgrades` is purged if installed (Debian's genericcloud and Ubuntu's cloud images ship it, enabled);
apt's timers (`apt-daily`, `apt-daily-upgrade`, `apt-listchanges`) are
each disabled and masked on its own, so a unit the parent lacks doesn't keep the others on and a guest's first boot,
which applies systemd's presets, can't enable them again (Proxmox's Debian 13 and Ubuntu 24.04 container templates both
did); apt-daily's two services are masked. On an Ubuntu parent, the timers and services that fetch by
themselves are masked the same way (`motd-news`, `update-notifier`'s download and motd timers, Ubuntu Pro's `ua-timer`
and the ESM cache and apt news its apt hook starts, fwupd's metadata refresh); the login message's new-release check is
off (`Prompt=never`), and snapd (in the cloud image; Proxmox's container template has none) is purged unless the recipe
sets `keepSnapd: true` ([tree.md](tree.md#recipes)): it refreshes its snaps by itself, which no rebuild records. A purge
that would remove any other package fails the build instead of removing it.

A created container's first boot applies the presets in full (`pct create` deletes `/etc/machine-id`), and EL's
templates end theirs with `disable *` (Rocky Linux 10's `99-default-disable.preset`), which disabled every unit a
component had enabled: the rpm family's container seal writes each unit then enabled, and each template's enabled
instances, as `enable` lines in `/etc/systemd/system-preset/50-<naming.unit_prefix>-enabled.preset`, which sorts before
the distribution's files, so first boot keeps them (a same-identity refresh's extracted image carries the file too). A
VM's first boot tries the same and fails while `/etc` is still read-only ("Failed to populate /etc with preset unit
settings", Rocky Linux 10's cloud image, 2026-12-17), so no VM seal writes one.

**Container:** `pct create` from the cached template, the same phases through `pct exec`, a seal, the baseline, and an
export of the subvolume as `.tar.zst`, read as the container's mapped root. Its baseline skips what Proxmox writes
from the container's config at every start, the network file its distribution's (`/etc/network/interfaces` on
Debian and Alpine, systemd-networkd's `/etc/systemd/network/eth0.network` on Ubuntu, NetworkManager's
`eth0.nmconnection` and `/etc/sysconfig/network`'s hostname on AlmaLinux and Rocky Linux;
`integrity.BASELINE_SKIP_LXC_NET`). An AlmaLinux or Rocky Linux VM's baseline skips what its cloud-init and
NetworkManager write at a guest's first boot (`cloud-init-<interface>.nmconnection`, `/etc/resolv.conf`;
cloud-init's `/etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf` isn't skipped: their VM seal writes it
with cloud-init's fixed content, mode 0600, `instance.NM_DROPIN_DNF`, so the baseline holds it and an audit reports
anything else there, and a guest whose cloud-init renders no network through NetworkManager still gets its EUI-64
default for IPv6 addresses; nor is `/etc/locale.conf`, since EL's `/etc/profile.d/lang.sh` evaluates it in login shells: their
VM seal writes cloud-init's default, `LANG=en_US.UTF-8`, which a default first boot rewrites byte for byte,
`instance.LOCALE_DNF`, so only a guest whose user data sets another locale reports it; kdump's initramfs under `/boot`
isn't skipped either: their VM seal disables and masks `kdump.service`, `instance.MASK_KDUMP`, so a guest's first boot
doesn't write it, and removes `crashkernel=`, unless the recipe keeps both with `keepKdump: true`; nor is rpm's
`/usr/lib/sysimage/rpm/rpmdb.sqlite-shm`, SQLite's index of the database's WAL, which the first `rpm` in a guest
makes: being under `/usr/lib`, which the code rule never skips, it has a narrower rule of its own instead, below), an
Alpine VM's what its cloud-init and dhcpcd write (`/etc/network/interfaces`, `/etc/resolv.conf`, and cloud-init's
`/etc/udev/rules.d/70-persistent-net.rules`, one rule pinning `eth0` to the guest's own MAC;
`integrity.BASELINE_SKIP_VM_DISTRO`). That udev file is skipped by path, not checked by content, so an audit doesn't
see a rule added to it. An Alpine VM's `/etc/inittab` isn't skipped, though an audit reports it changed in every
guest: Alpine's initramfs rewrites its serial getty line at every boot from the kernel command line
(`autodetect_serial`), such as `ttyS0::respawn:/sbin/getty -L 0 ttyS0 vt100` for a guest with a serial port. That
line is expected; any other change to the file isn't, and the file runs commands as root at boot, so it stays
audited.

**SELinux** (an AlmaLinux or Rocky Linux VM; Proxmox containers run none): the build instance's user data empties the
guest agent's
RPC allow-list (`/etc/sysconfig/qemu-ga`, which leaves out `guest-exec`) and makes the agent's own domain,
`virt_qemu_ga_t`, permissive, so the steps it runs aren't confined to what the agent alone may do; the rest of the
system stays enforcing, and both stay in the image, since a launch drives the guest through the same agent (the
maintainer's choice; why not EL's `virt_qemu_ga_run_unconfined` boolean: [threat model](threat-model.md#a3-controls-a-running-guest)).
A recipe that sets `agentPermissive: false` ([tree.md](tree.md#recipes)) gets neither in its image. The
module is loaded before the list is emptied: if `semodule` fails, the list stays (logged in the guest, to its journal
and console, and tried again by cloud-init's later copy), so the build fails waiting for its agent, its message
pointing at the console, rather than running steps in a confined domain; a guest with no `semodule` at all has the
list lifted anyway. Files a step writes can carry the label of the directory they were made in rather than the
policy's, so the seal runs `restorecon -R` over every tree a build writes in, once, instead of a full relabel
(`/.autorelabel`) at every guest's first boot.
The build container is restarted once after `apt full-upgrade`: Proxmox edits some files at every container start
(the console tty in `container-getty@.service`), and a package the upgrade installed may have just replaced one, so
the image would hold the package's copy and every guest Proxmox's. Then, before the components, ssl-cert is purged
(`integrity.purge_ssl_cert()`), with its snakeoil certificate, key and hash link (and the `ssl-cert.service` drop-in
below, where the parent image has it; one named under an older `unit_prefix` too, if it's byte for byte the one
pvebakery writes): Proxmox's `pct create` deletes that key and installs a unit that makes a new
pair, named for the guest, at its first boot, so they'd differ in every guest. When the purge would remove another
package (one that needs ssl-cert: a template's mail server, say), or a component installs it again, it stays, and the
baseline skips the certificate and key (`integrity.BASELINE_SKIP_SNAKEOIL`, in the manifest's `baseline.skip`) and their
hash link in `/etc/ssl/certs`. Where the kept ssl-cert has its own `ssl-cert.service`, enabled (Ubuntu's, which runs
when the key is missing), the image loses the pair, its hash links and Proxmox's unit right before the seal
(`integrity.STRIP_SNAKEOIL`): otherwise a guest's first boot ran both units, both took debconf's lock in
`make-ssl-cert`, and Proxmox's failed, with the image's hash link left beside the guest's new one. With no key in the
image, a guest's create installs no unit, `ssl-cert.service` makes the guest's pair alone, and such an image holds no
private key. The image also gets a drop-in for that unit,
`/etc/systemd/system/ssl-cert.service.d/<unit_prefix>-early.conf` (`integrity.SSL_CERT_EARLY`; `DefaultDependencies=no`,
`After=sysinit.target`, `Before=basic.target shutdown.target`, `Conflicts=shutdown.target`; under `[Service]`,
`TimeoutStartSec=2min`, as a hung `make-ssl-cert` would now hold up every service), so the guest's pair is made before
any service with default dependencies starts: the package's unit is ordered only before `multi-user.target`, and a
service that reads the pair without waiting for the network could start first and fail where it used to find the
image's. After `sysinit.target`, not before it: `make-ssl-cert` writes its temporary files in `/tmp`, which
`systemd-tmpfiles-setup` empties during `sysinit.target`. Another limit: ordered before `basic.target`, the drop-in
covers every unit with default dependencies; a unit that sets `DefaultDependencies=no` itself and isn't ordered after
`basic.target` isn't ordered after `ssl-cert.service` either, and if it reads the pair it must add
`After=ssl-cert.service`. The baseline records the drop-in like any image file. Checked on a real Proxmox VE 9 node
(2026-12-14), in an Ubuntu 24.04 container with nginx and postfix both serving the pair, at its first boot and again
after a same-identity refresh: `ssl-cert.service` finished before `basic.target`, which waited for it, and nginx,
postfix and sshd all started after it, with no failed unit. Without such a unit the pair stays and Proxmox's unit makes
each guest's. Either way a created guest's pair and link differ from any image's. A same-identity refresh doesn't use
`pct create` (it extracts the image into a new root filesystem), so it does create's part itself before the new root
filesystem's first start (`guest.CtGuest.first_boot`, as pve-container's `post_create_hook` does): it deletes
`/etc/machine-id`, so that start is a first boot (the image's is empty, and systemd counts an empty one as no first
boot), and, where the image keeps the pair, deletes the image's key and writes and enables Proxmox's first-boot unit,
`proxmox-regenerate-snakeoil.service` (`ConditionFirstBoot=yes`), unless the image already holds it, as it does when its
build container's create installed it: kept as it is then, so the refreshed guest's files match a created one's. So a
refreshed container makes its own pair at its first boot either way: `ssl-cert.service` where the image's pair was
removed, Proxmox's unit where it was kept. Without this, a container refreshed from an image that kept the pair booted
with the image's own private key, shared with every other guest refreshed from it. The
snakeoil hash link's name is the certificate's subject hash, new in every guest, and a path pattern that matched it
would hide every CA's hash link there too, so it's skipped by its target instead: a symlink directly in
`/etc/ssl/certs`, named like a hash link (`????????.*`), whose target is exactly `ssl-cert-snakeoil.pem` or
`/etc/ssl/certs/ssl-cert-snakeoil.pem` (`integrity.BASELINE_SKIP_LINKS_SNAKEOIL`). OpenSSL trusts a certificate there
only through its hash link, so this is what lets root in a guest swap a CA of its own in for the snakeoil certificate
unseen ([threat model](threat-model.md#a3-controls-a-running-guest)); an image whose ssl-cert is purged skips none of it. The rules are in the
manifest's `baseline.skipLinks` and in the baseline's `# skip-link:` header line, space-separated like `# skip:`, each
`<pattern>-><target>`: an audit must skip a symlink whose path matches the pattern (`*` and `?` never match `/`, and
never a path any part of which is named like code) and whose target, the link's text as `find -printf %l` prints it,
unresolved, is exactly `<target>`, and nothing that isn't a symlink. A baseline without the line (one recorded before
it existed), or whose line ends at its colon (`# skip-link:`, no space), has no link skips. Every other link, file and
directory there stays audited.

**The parent is hashed at every build** against its index's checksum (the algorithm the parent's descriptor names),
whoever put the file in the storage. A mismatch
is deleted and the build backs off, so the next run downloads it again.

**Test instance:** a fresh instance from the *exported* artefact, not the build instance, runs each component's `test`
phase (with `keepAutoUpdates: true`, after stopping and masking apt's timers in it and waiting for a run already
started, so nothing installs updates under the tests; `integrity.TEST_HOLD_APT`), the health checks of the launch
templates that use the recipe (`healthCheck.baked`), a CVE scan with the parent's own scanner (recorded in the manifest,
never blocking): `debsecan` for both Debian parents; for both AlmaLinux parents, the same `oscap` evaluation as Ubuntu's
below with AlmaLinux's ALSA OVAL (`security.almalinux.org`, one definition per advisory, every fix free, its CVEs'
impact read as Ubuntu's priorities: Important as high); for both Rocky Linux parents, which have no OVAL for release 10,
the test instance's own `dnf updateinfo list --security --with-cve` (`scans/updateinfo-scan.sh`): the CVEs of the
security advisories its installed packages lack, from the same `updateinfo` the security index reads, high those of an
Important or Critical advisory, and `remote` recorded as unknown (null: `updateinfo` has no CVSS vector); fewer than 100
security advisory lines known means dnf read no `updateinfo`, recorded as unknown, never as zero; for both Alpine
parents, which have no OVAL and no CVE query in apk, `alpine-secdb`: the test instance lists its release and its
installed packages, each with its origin, from apk's installed database (`scans/apk-scan.sh`), and the runner counts the
distinct CVEs of every fix in that release's secdb (`main` and `community`, over HTTPS) newer, in apk's order, than an
installed package of its origin; secdb has no severity, so `high` and `remote` are both recorded as unknown (null), its
ids that aren't CVEs (GHSA, XSA and the like) aren't counted, and a secdb that can't be read is recorded as unknown; for
the Ubuntu parents (each release's own USN file, by the image's codename), OpenSCAP's `oscap` evaluating Canonical's USN
OVAL (one definition per Ubuntu security notice, true when the image lacks that notice's fixed versions), installed only
in the test instance. The file comes over HTTPS from `security-metadata.canonical.com` (Canonical signs nothing for it);
a file older than 14 days, for another release, or with any notice evaluated as error or unknown, or missing from
oscap's results, or with no notice saying "No subscription required" (the phrase that marks a free fix: reworded,
notices with both kinds of fix would count as Pro), is recorded as unknown; "Available with Ubuntu Pro" reworded alone
would count Pro-only notices as free, more fixable CVEs, never fewer. `oscap` needs memory: it peaked at 980 MiB on the
55 MB OVAL file (measured 2026-12-11), so `check` refuses a VM pipeline on an Ubuntu parent whose infrastructure has
`memoryMiB` under 2048, and warns (passing) for a container one, whose scan passed in a 1024 MiB container
(`schema.memory_short`). A refusal stops every command for the tree until the infrastructure is changed, not only that
pipeline's builds. In a 1024 MiB VM the kernel killed it inside the guest agent's cgroup and systemd restarted the
agent, which then answered "PID … does not exist": a scan killed like that, or exiting 137 (SIGKILL), is recorded as
failed, its error naming memory, and the agent is waited for again before the reset measurement. Any other agent error
still fails the build. A parent with no scanner, a scan that can't run, or output the scanner's parser doesn't
understand is recorded as unknown, never as zero vulnerabilities, and the build notification and the weekly summary say
"CVEs unknown". Only an image whose tests and health checks pass is published.

**Integrity baseline:** recorded on the build instance after the seal, before the export, so it describes exactly the
system the image holds: sha256 and metadata of every file under `/usr`, `/etc`, `/boot` and `/opt`, minus a fixed
skip list of what a first boot or a launch rewrites, and the recipe's own `baselineSkip` patterns. A path the image
doesn't have (Proxmox VE's Alpine container template has no `/boot`) is left out of the lists but still named in the
baseline's `# paths:` line and the manifest's `baseline.paths`, so an audit reads it as empty. pvebakery records the
baseline; comparing a running guest with it is an audit you run yourself. The lists come back through a file in
the instance's `/run` (0600, removed afterwards), read in chunks of `AGENT_OUTPUT_CHUNK` (384 KiB, 512 KiB as base64)
and checked against the file's size and sha256 (`instance.Instance.exec_large`): Proxmox VE 9 times out a single
`exec-status` answer of a few MB (measured 2026-12-11, Proxmox VE 9), and an Ubuntu 24.04 image's baseline is about
5.7 MB, about 15 reads. A read whose agent call fails is tried twice more (the reads are idempotent), and all the reads
together get about 30 minutes. A read short, cut or changed fails the build, never recording half a baseline. The
readers whose result a short read would quietly change refuse a command's stdout the agent itself cut (its
`out-truncated`): the package list, a refresh's read-back of a guest's file and the warm pool's key reads fail their
step, the CVE scan is recorded as unknown, and the `apt-cache madison` check counts the image's missing fixes as
tried. The other reads of a command's stdout don't check it, as each fails safe on short output or reads too little
to be cut: the file sync's comparison, the warm pool's file, state and clock reads, the config directory's check and
the data volume's marker. A command whose exit code is all that's read (a component's phase, a health or handover
check) behaves as before (`instance.Instance.exec`'s `cut`). A container's comes back the same way, through
`pct exec`'s pipe, in one read.

**`baselineSkip`** lists the files a recipe's guests write after the build, from its launch or its own services, so an
audit doesn't report them as drift: `baselineSkip: [/etc/pvebakery/app/state/*]`. A pattern must be under
`guest.config_dir` (`/etc/pvebakery` by default), the site's own directory. That's an allow-list: no list of the
system's directories could name every one whose files root runs or loads. `config_dir` itself is already kept off
those (`config.NEVER_SKIP`), and every build fails if a package in the image owns it or anything under it. The
baseline already skips `<config_dir>/*` and `<config_dir>/secrets/*`; a pattern reaches the levels below.
`<config_dir>`'s own entry is recorded: once no package owns it, the build makes it 0755 and root's
(`integrity.OWNED_CHECK`), so an audit sees a `chmod` or `chown` of it. Its file name and the directories below
`config_dir` may hold the wildcards `*` and `?`, which never match `/`, so a wildcard directory stands for exactly one
level and a pattern names files at known depths, never a whole tree; no directory below `config_dir` in it may be
named like a directory of code (`bin`, `sbin`, `lib`, `lib64`, `libexec` and the like). `pvebakery check` refuses
anything else. `*` and `?` match a leading `.` too. And whatever a wildcard matched, no skip ever matches a path any
part of which is named like code, a directory or the entry itself (`integrity.match_skip`). That's names only: a skip
can't tell code from data otherwise, and whatever it matches goes unaudited, so code a launch hook would write belongs
in the image, and the hook pushes data only. For the same reason `check` refuses a launch template's secret, or a
`files` path below `config_dir`, named like code: the built-in skips wouldn't cover it, and every audit would report
it. The baseline and the image's manifest record the skips it was taken with, so an audit skips exactly those, and a
changed list takes effect from the next build. That code rule is why a baseline's first line says `v3`, and the
manifest's `baseline.format` 3: an audit applies each baseline's own version's rules: a v3 baseline's with the code
rule, a v2 one's without it (its `<config_dir>/*` did skip an entry named `lib`), and it refuses a version it doesn't
know rather than skip by other rules.

**SQLite shared-memory files** (format v4): an AlmaLinux or Rocky Linux VM's rpm database is SQLite in WAL mode, and the
first `rpm` a guest runs makes `/usr/lib/sysimage/rpm/rpmdb.sqlite-shm` beside it, the WAL's index and lock state, which
SQLite rewrites as it uses the database (measured on Rocky Linux 10, 2026-12-17; AlmaLinux 10 has the same rpm and
database; [issue 168](https://github.com/sethkor/pvebakery/issues/168)). A path skip
can't reach it (the code rule above), and loosening the code rule would hide code, so such a file has a rule of its own,
narrower than a skip (`integrity.BASELINE_SKIP_SHM_VM_DISTRO`): its exact path, no wildcards, an absolute path ending
`-shm` (`integrity.SHM_RULE`), recorded in the baseline's `# skip-shm:` header line (after `# skip-link:`,
space-separated; only a v4 baseline has the line, always with at least one rule) and the manifest's `baseline.skipShm`.
An audit ignores a rule that isn't such a path. The baseline leaves that path out of both lists. An audit passes the
guest's entry at exactly that path, unreported, only while it's a regular file whose mode, owner and group are exactly
those the baseline recorded for its database (the path less `-shm`, itself a regular file there), and that mode has no
execute, setuid, setgid or sticky bit (SQLite gives the `-shm` its database's mode, and, as root, its owner and group),
and its content is exactly a WAL index SQLite makes over an empty WAL (`integrity.match_skip_shm`,
`integrity.wal_index_empty`; [SQLite's format](https://www.sqlite.org/walformat.html)): 32 KiB, both header copies
version 3007000, initialised, no frames, page size or count, with SQLite's checksum (little-endian, x86-64's and
arm64's order), no backfill, read mark 0 zero and marks 1 to 4 each 0 or unused, and every other byte zero but the
header's two salts. Those are both zero, or the first is 1 and the second any value. That's what a guest's rpm leaves
while the database and its `-wal` match the baseline: the first open after the last close truncates the file and
rebuilds the index, with no salts, from the WAL, which the image holds empty (no frames; one with old frames would give
every guest an index with their salts and count, reported), and a write changes the database or its WAL, which an audit
reports anyway. If that first open is read-only (`rpm -q`), the salts stay zero. A read-write open that changes nothing
(`rpm --initdb`) ends with a checkpoint that restarts the WAL: SQLite adds 1 to the first salt and makes the second
random. So root can keep next to nothing there: the bytes are fixed but for four read marks, each one of two values, and
the 4 bytes of the second salt. A first salt above 1 is reported: it takes another such checkpoint while some process
still has the database open, and the next first open sets the salts back to zero. Checked 2026-12-18 against SQLite
3.55's own `-shm`, and 2027-01-02 on an AlmaLinux 10 guest with SQLite 3.46: no salts after a read-only open, salts
after a read-write one, which an audit without the second form reported, a false alarm. A guest whose index differs
reports it. An audit reads the file's bytes for this, and only a regular file (its first 32 KiB and one byte are
enough). **This tightens v4's rule after v0.7.0 to v0.9.0 published it without the content check; the baseline's bytes
and its format number are unchanged.** An audit written to the earlier rule still reads v4 and passes the file on its
type, mode, owner and group alone, any content included, until it adds `integrity.wal_index_empty` (copy that block
unchanged; a copy made from v0.9.1 to v0.18.1 lacks the salts' second form, and reports it). Anything else there, a
symlink, a directory, an executable, another mode or owner, other bytes, is reported, and so is a file of that name
anywhere else, the database itself and its `-wal`.
Containers have no rule, and need none: an AlmaLinux 10 container's image holds the file (the container seal leaves the
one the build's reads made), and a guest's first `rpm -q` rewrote it with the same bytes, which an audit passed
(measured 2026-12-21). Nor do other distributions: Debian's and Ubuntu's dpkg database is under `/var`, outside the
baseline, and Alpine's apk database isn't SQLite. A baseline with skip-shm rules is format v4 (its first line says `v4`,
the manifest's `baseline.format` 4): v3's layout and rules, and that line. An audit that knows only v3 refuses it, as
above, rather than report the `-shm` by v3's rules or misread the new line; it needs updating to accept v4 and apply the
rule. Every other baseline stays v3, exactly as before.

**Publish:** the image and its JSON manifest (resolved versions, sha512, CVE counts or unknown, the baseline's skips,
the recipe's `expectsSecrets` if it has any, and `agentPermissive: false` when the recipe sets it, so an audit can
tell an image whose guests' agent is confined) go into the image store, named
`<image_prefix>-<recipe>-<x.y.z>-<build>`. The manifest's `parent.sha512` is pvebakery's own
sha512 of the parent file it checked before the build, computed locally: for a sha512 upstream that's the digest
it was checked against, and for a parent whose upstream publishes another algorithm the file is hashed once more, so
the field keeps its name and meaning. Its `cves` is either the counts, `{fixable, high, remote, scanner}`
(`scanner` a free string naming the scanner as run; `high` null where the scanner has no severity, Alpine's secdb, and
`remote` null where the scanner can't tell, Rocky Linux's `dnf updateinfo` and Alpine's secdb; Ubuntu's OVAL scan adds `pro`, the further CVEs of notices
whose fixes are all in Ubuntu Pro, which `fixable` leaves out: an image without a Pro subscription can't take them;
the split is per notice, so a notice with any free fix counts all its CVEs as fixable), or, when the scan couldn't
tell, `{error, unknown, scanner}`:
`unknown` says why (`no-scanner`, with no `scanner`; `failed`; `unparsed`) and `error` gives the detail. A manifest
written before `unknown` existed has only `error`, read as `failed`.

**A failed build** is recorded, so the same inputs aren't built again until one changes, and alerts. Its instances are
destroyed, or kept for inspection with `terminateOnFailure: false`; a test instance that held test secrets is always
destroyed. A systemd stop during that cleanup ends the run once it's done; one just after a good build leaves the image
recorded and published on the runner, and the next `distribute` copies it. A build stopped while it builds or tests, by
its unit's time limit or an operator's `systemctl stop`, is recorded like any other failure. One stopped because the
runner is shutting down alerts but isn't recorded, so the next daily run builds it if it's still due
(`systemctl is-system-running` tells the two apart; no answer counts as a shutdown). A failure that fixes itself (no
free space, a parent download, an unreachable build node, a `testSecrets` source that's down) isn't recorded but backed
off for 6 hours.

**A new guest's create**, a build's or a launch template's, may take 15 minutes, a VM's disk import or a container's
image extract included. Then its Proxmox task is stopped on the guest's node (coreutils' `timeout` sends a TERM to `qm`,
`pct` or `pvesh`, which passes it on to its task): the task ends its `qemu-img` or `tar` and removes the half-made disk
and guest itself. If it hasn't ended a minute later, or the SSH connection to its node dropped, the failure says that it
may still run. A systemd stop waits for the create to end first, then cleans up: usually a minute or two, at worst 16 or
17, which a node's shutdown waits for too. Cut short, it would run on over a half-made guest. A container that a stop
finds just made is kept, not set up: the ❌ says to destroy it.

**Test secrets** (`testSecrets`) are read in `pipeline.build` before any instance is made: files from `secrets.dir`, and
`{source, ref, as}` entries through the same runner, memo and sanitised errors as a guest's
(`secretsrc.read_testsecrets`). They go only into the test instance's tmpfs. A source's failure there is a ⚠️, never a
❌: a temporary one backs off (`config.BACKOFF_STEPS`) and is reported per source at the end of the read
(`report_sources`); a permanent one is recorded, with one ⚠️ for the pipeline (at most one a day). The source entries'
refs are an input of that record, but they live in a sidecar, `testsecret-refs.json` beside `backoff.json`, not in
`state.json`, whose strict keys would stop an older pvebakery reading it after a rollback; `plan()` retries when they
differ. `secrets_present` and the record's `testSecrets` map cover the file entries only.

## Distribution and lifecycle

Every published image, its manifest and its baseline are copied to every online node's storage (`storage.pve_id`)
over the cluster's root SSH, with host keys pinned by the cluster's `ssh_known_hosts`, and the checksum is checked
again on arrival. Each node keeps the newest N images per recipe, and the newest N of each parent a recipe names. N is
the smallest `lifecycle.keep` set in any distribution file, applied to every recipe and parent alike, or 5 when none
sets one. So a distribution with `keep: 2` beside one with `keep: 3` makes every node keep 2. A pipeline's own
`lifecycle.keep` replaces N for its recipe's images only.

A pipeline with `keep: 0` publishes nothing: its image is built, tested and deleted, and never copied or archived. Its
manifest stays as the build's record, marked `published: false`, with no `sha512`, `size` or `baseline`; the build
number, the image's age and the security fixes it lacks go by it as usual. Images the recipe published before the
change are pruned like any others at the next distribute (archived first with `hooks.archive` set, then through the
runner's recycle bin). Raising `keep` from 0 makes the pipeline due if its last build wasn't published; if it hasn't
built since `keep` became 0, run it once by hand (`pvebakery run <name>`), as its last image may be pruned already.

A built-in parent that no recipe names (any version, enabled or not) keeps none of the builds its record,
`parents.json`, lists: they're all deleted, and `pvebakery cache` downloads it again once a recipe names it. `cache`
records every build it resolves, whether it downloaded it or found it already there. `distribute` logs a line naming each unnamed parent when it starts
deleting its recorded builds, and skips a malformed entry in the record (that entry's builds are only trimmed to N).
pvebakery treats a file in its storage named like a parent's build
as its own: one downloaded there by hand is trimmed to the newest N too, and once `cache` has recorded that build
(it was there when a recipe named the parent), it goes with the rest when no recipe names the parent. Only a build the
record never listed is kept for being unnamed. A parent a running build uses is kept until that build ends
([which jobs run side by side](#which-jobs-run-side-by-side)).

Two kinds of older image are never pruned, however many builds come after them: one a launch template pins, and one
a guest still runs (the image its note names, on any node; say a guest whose refresh is held after a failure, or whose
template moved to another recipe). When the guests' notes can't all be read (a guest's node offline, `pvesh`
failing), no recipe image beyond the newest N is pruned anywhere until they can; parents are pruned as usual, since no
guest runs one, and the node's storage grows by each build until the notes can be read again (the log says how many
images each node kept, and a ⚠️ alert says so at most once a day). There's no age limit: an image a guest on an
offline node runs is the one it would be remade from, so it stays however long the node is gone. So a run of builds
can't delete what a guest was made from; the log names each image kept because a guest runs it, once per node per
distribute.

### A runner whose manifests are behind

An image's manifest is each node's own copy, pushed by the node that was the runner when it was built; `state.json`,
which records each pipeline's last good build number, is the cluster's. So a node that was offline while another built,
and is the runner next (a `runner.check` that follows a lease, a `runner.node` changed in the site config), has a
`state.json` that names a build it has no manifest of. Its newest build of that recipe isn't the newest. For such a
recipe (`distribution.manifests_behind`), until its manifests are there:

- **No image of the recipe is pruned on any node**, no baseline is removed on any node (the newer image's is one this
  node doesn't know to keep), and the recipe's record in `state.records` isn't written. Images this node does know are
  still copied to nodes that lack them, and its manifests still go to every node.
- **No guest of the recipe gets a newer image**, unless its launch template pins one: the image a guest already runs
  (`guests.json`'s) is its target meanwhile, so the guests on the newer build stay on it rather than being swapped down
  to an older one. The refresh's log names each guest whose image change waits (`refresh <name>: not refreshed to a
  newer image: this node's manifests are behind for <recipe> (…)`), and it isn't a failure. A guest that was never
  made waits, and so does one whose template has since moved to this recipe from another.
- **The rest of a refresh goes on:** HA and replication settings, the files, a container's resize, the drift warning, an
  older template VM's removal, and a swap that was cut off is put back. A swap onto the image the guest runs does too (a
  secret rotation, drift applied by name, an `onDemand` guest's fresh disk, a warm pool's worker made again for its
  dispatcher's new slot or key), if this node has that image's manifest, whose sha512 the image is checked against.
  Without that manifest nothing is swapped: a rotation waits, with a ⚠️ at most once a day naming the image, and is
  tried at the first daily check after the manifest is there; a refresh by name, a pool or a lost template VM that
  needs it fails with a ❌, the guests left as they were. A pool's worker out of date by image only is left.
- **A ⚠️ alert says so at most once a day** (one from a distribute, and one from a refresh whose guests' image change
  waits, which names them), naming each recipe, the build `state.json` records and the newest this node has a manifest
  of.

It ends by itself when this node builds the recipe again (its new build is then the newest everywhere), though the
builds in between stay without a manifest there, so that node can't use one as a pin. To end it at once, copy the
manifests from a node that has them: the alert gives the command (`rsync -a --ignore-existing` of
`<storage.base>/lib/images/` from that node; manifests never change once written, so nothing is overwritten). When
`state.json` can't be read at all, every recipe counts as behind until it can, and no unpinned guest is refreshed at
all, not even its settings: this fails closed, and only delays a prune or a refresh.

A recipe removed from the tree (no recipe file, and no launch template names it) with no manifest on this node counts
only while an online node still has an image of it, or a guest runs one. It then holds up the clean-up, with the daily
alert from `distribute`, until its manifests are copied, or its images are deleted and no guest runs one: it can't be
built again. If a node can't be listed, it counts for that run. With no image left it's ignored, so a pipeline removed
with all its images and manifests doesn't keep every recipe's baselines for good. An offline node's images count once
it's back, and until then its baselines aren't touched. The record itself stays in `state.json`: a pipeline of the same
name and recipe added again goes on from its build number, so no image name is used twice. A removed recipe this node
has an older manifest of still counts, until the newer ones are copied, or its images and the manifests here are
deleted. One whose recipe file is still in the tree always counts, even with its pipeline gone.

A pipeline record without a build number can't say any of this. The lifecycle then still doesn't take an image with no
manifest on the runner for the oldest: it places it by the build number in its file name, which only ever grows per
recipe, so a build newer than every one the runner knows is the newest. An image a launch template pins is never
pruned, with or without a manifest on the runner.

### The recycle bin

A pruned image can't be rebuilt as it was: every build upgrades its packages, so a rebuild is a different image.
So the runner, whose copy every node's comes from, moves an image the lifecycle prunes into its recycle bin,
`<storage.base>/store/recycle` (same dataset as the storage, so it's a rename; Proxmox doesn't list it), instead of
deleting it; the other nodes delete theirs. It stays there for `lifecycle.recycleDays` (default 7; the smallest set
wins), then is deleted for good. `recycleDays: 0` turns the bin off and empties it at the next distribute.

- **Getting one back:** pin it in a launch template (`pin: <file>`). The next refresh or distribute takes it out of
  the bin, and distribute copies it to every node, as it does any pin. Its manifest was never removed, and its
  baseline was kept on the runner. If the storage already has a file of that name, the two are compared: the bin's copy
  is deleted only when the storage's is the same file or the one the manifest records, replaces it when only the bin's
  is, and otherwise both stay, with a log line and a ⚠️ a day until one is deleted by hand. A pinned image that couldn't
  be taken out is never expired: it stays in the bin past its `recycleDays`, and the next refresh or distribute tries
  again.
  A refresh runs before its own distribute, so a guest on a node other than the runner may fail that first refresh
  with `<image> isn't in <storage>:import on <node> yet`. That failure isn't held: the next refresh, after the copy,
  uses the image. Run `pvebakery distribute` after the pin to avoid it.
  Remove the pin and, once no guest runs it, the lifecycle prunes it into the bin again, its `recycleDays` starting
  over.
- **Space:** the bin counts against the dataset's `storage.quota`, since moving an image in frees nothing. Before a
  build or a parent download fails for lack of room on the runner, the bin is emptied, oldest first, until there is
  room; each image deleted early is logged. An image that a launch template pins is left for the next refresh or
  distribute to take out: a build empties the bin before it holds the library lock, so one may be doing that. Nothing
  else empties it early: the runner's logs and journals can still fill the quota while the bin holds space, so size the
  quota for `recycleDays` of builds. A build makes room once per node, for its largest need, and counts each deleted
  file's blocks as freed (ZFS frees them a few seconds later). With snapshots on the dataset a delete frees nothing
  until they go, so that count is optimistic and a build can start then run out of room: keep snapshots off
  `storage.dataset`, or leave room for them in the quota.
- **Logs:** `lifecycle: <file> moved to the recycle bin on <node>`, `… taken out of the recycle bin …`, `… deleted
  for good from the recycle bin …`, `… deleted early from the recycle bin …`.
- **Limit:** the bin is the runner's. If another node becomes the runner, the old runner's bin stays where it is
  and is expired only when that node is the runner again; delete it by hand (root) if it won't be.

### The archive

`lifecycle.keep` trades rollback depth for node disk, and the recycle bin only holds a pruned image for days. An
archive keeps rollback depth without the disk on every node: the nodes hold the newest few, the archive the rest.
pvebakery stays backend-neutral: two optional hooks in the site config ([config.md](config.md#hooks)) do the
storing. Proxmox Backup Server suits it: `proxmox-backup-client backup <name>.img:<path>` into a namespace of its own
deduplicates across versions, and its own prune job decides how long they stay.

- **`hooks.archive`:** before the lifecycle deletes a recipe image (an image a launch template pins, or a guest runs,
  is never pruned, so never archived), it runs the hook once for that image in the distribute, on the runner, where
  the image is in its storage or its recycle bin (on the node pruning it only if the runner has no copy). The image is
  deleted on any node only once the hook exits 0; until then every node keeps it, the log says `lifecycle: <file> kept
  on <node>: not archived (<why>); the next run tries again`, a ⚠️ alert says so at most once a day, and each
  distribute tries again; its baseline stays on the runner meanwhile, and is copied from there to the node first when
  the hook runs on one (a copy that fails, or checks wrong, is not archived). The runner keeps the baseline of every
  image any node still holds, and removes no baseline in a distribute where a node was offline or failed, since that
  node may hold an image not archived yet. The other nodes then keep their old baselines too, as one of them may be the
  next runner, except those distributed to before the node that failed. A node that is gone for good, or fails every
  time, blocks that clean-up until it's removed from the cluster (`pvecm delnode`) or works again. A node that becomes
  the runner has only the baselines it holds itself (Limits, below, says how to put one back). An image with no
  manifest on the runner can't be checked on its way back, nor one whose baseline the runner has lost be audited, so
  neither is archived, and each is kept. With no hook set, the lifecycle is as above.
- **Oldest first:** a recipe's waiting images are archived in the order they were built, whichever nodes hold them, so
  a store that prunes by when a snapshot was made (Proxmox Backup Server's `keep-last`) keeps the newest images. One
  the hook doesn't take, or the distribute has no time for, holds back the recipe's newer ones until the next
  distribute; other recipes go on. An image that can't be archived until someone acts (no manifest on the runner, or a
  lost baseline) holds nothing back, as that could be forever; a baseline on the runner that doesn't match its
  manifest does, when the hook would run on another node, until you put the right one back. The order covers what a
  distribute finds to prune when it starts, so an older image still comes after newer ones when it becomes prunable
  later: a guest ran it or a template pinned it, its node was offline, couldn't be listed or was behind, or its lost
  baseline was put back.
- **`pvebakery restore-image <image>`:** on the runner, `hooks.restore` writes the image and its baseline to `.part`
  files; the image's sha512 and the baseline's sha256 must match the image's manifest (manifests are never
  removed), or both are deleted and nothing is restored. Then the image is in the runner's storage, as a
  published one: pin it in a launch template before the next distribute, which copies it to every node. Unpinned,
  that distribute prunes it again (giving it to `hooks.archive` again, which already has it). An image still in the
  recycle bin needs no restore: pin it.
- **Limits:** the hook runs as root, as every hook does. Each archive gets what's left of the distribute's 15 minutes
  (at least 30 s, at most 10 minutes, plus 15 s before `timeout` kills it; pvebakery stops waiting 30 s after the time
  is up), and the archives run in the prune, before that run's copies, so a slow archive delays copying a new image to
  the other nodes until the next distribute, and a first archive of a large image to a slow backend can time out and be
  tried again at the next run. A timeout stops the hook's whole process group (coreutils' `timeout` on its node), so a
  backup client it started doesn't race the retry; one that leaves the group isn't stopped. An archive that keeps
  failing, even for one image only, keeps that image and the recipe's newer ones past `keep`, and storage grows until
  it works. An image whose baseline the runner has lost is kept too (its newer ones aren't), with the daily ⚠️, until
  you put the baseline back: if another node still has `<storage.base>/lib/baselines/<image>.files.gz` (`<image>`
  without its `.qcow2` or `.tar.zst`), check that its sha256 is `baseline.sha256` in the image's manifest
  (`<storage.base>/lib/images/<recipe>/<version>-<build>.json`) and copy it to the same path on the runner. The next
  distribute with every node that holds the image online then archives it. If no node has the baseline, the image
  can't be archived: delete it from each node by hand if you don't need it.
  Images already in the recycle bin when `hooks.archive` is first set were pruned without it: they are deleted for good
  when the bin expires them.

## Launch templates and guests

A launch template describes a guest. The image says *what* runs; the template says *where and as whom*: VMIDs, node,
cores, memory, CPU weight, disk, network (bridge, VLAN, MAC, address), secrets and files to write into it, a health check
(`baked`, the image's own command, and/or `command`, run in the guest), HA, replication, a data volume that outlives
the root disk, and when refreshes may happen (`refreshWindow`, in the site's `timezone`, and `idleCheck`, a command
the running guest answers before a refresh stops or swaps it), or that it's kept off between uses and refreshed only
when asked for by name (`onDemand`).

**Secrets** are named, not stored in the tree: a launch template lists names, and pvebakery reads each value from the
site's secrets directory (`secrets.dir`: root-only, in the cluster filesystem), or from a secret source (a secrets
manager, through a command in `secrets.sources`: [config.md](config.md#secretssources)), and writes it into the guest
under `<guest.config_dir>/secrets`, mode 0600. Images carry no secrets. Each path through a launch or refresh reads all
of a guest's secrets (`secretsrc.read_secrets`) just before its own first change to the guest (the idle slot's destroy
in `launch.refresh`, a same-identity VM's create or swap marker, a container's create or swap marker in
`containers.launch_ct` and `refresh_ct`), after any return that changes nothing. So a missing file or a failing source
fails it with the running guest untouched; it isn't held, and the next run tries again. Values live only in memory:
never on the node's disk, in a log line or in an error.

**Rotation by name.** A successful launch or refresh records a keyed fingerprint of each secret in the guest's
`guests.json` row (`secrets: {name: HMAC-SHA256}`, `secrets_key: <key id>`, module `secretprints`), in the same write
that records `active` and `image`. `pvebakery refresh <name>` of a guest on its target image reads its secrets beside
the template drift check (`configdrift.forced_drift`), and a changed, added or removed secret, or a row with no record
or another key's, swaps it onto the same image like template drift does (`swap_drift`'s `secrets_changed`; a container's
size alone needs no swap, below). Secret
drift is its own value, said separately in the summary; it never joins the template drift list. A guest that isn't
ours or isn't running isn't swapped for it.

**Rotation modes.** The scheduled run (`pvebakery refresh` with no names; `launch.refresh_all`'s `rotate`) checks an
up-to-date guest's secrets once its up-to-date pass is done (`secretprints.rotation_check`), at most once every 20
hours (`secrets_checked` in its row), and never in a build's refreshes. The template's `secretRotation` decides:
`auto` (two-slots' default, cattle) swaps it onto the same image through the same path as a refresh by name, `notify`
(same-identity's default, pets, and a two-slots template's with a `dataVolume`, whose swap stops it a minute or two)
posts a ⚠️ a day, `manual` never reads a source. A row with no record or another
key's gets a baseline, with one notice for the run, so an upgrade or a lost key is never a mass swap. A rotation swap
is onto the image the guest runs, so `held()` can't hold it: one that fails its checks records the digest of the
fingerprints it tried in the guest's `holds.json` entry (`rotation`, with no `template`, so `held()` never takes it
for an image's hold), and the check doesn't try those values again on that image. Applying a value in place, without
a swap, is left out: it's patching, and with no old value kept there's no way back from a failed reload.

**History.** Secret sources were designed and validated in [issue 32](https://github.com/sethkor/pvebakery/issues/32),
which holds the plan and the live validation's results. The design pages it was built from (with what was deferred
to later phases and the provider survey) were removed once phase 1 was validated; they're in the history at
[docs/proposals/](https://github.com/sethkor/pvebakery/tree/46d2ced4b2caf807228c48e2f1b9e8ee0b0d9f19/docs/proposals).

**Before a guest is made or refreshed from an image,** pvebakery checks that the file on that node is the published
one: its sha512 must be what the image's manifest records. A file it didn't publish (planted in the storage, a pin
with no manifest, a damaged copy) is refused, and the guest keeps running what it runs.

**A VM** can run a `launchCommand` after each start and read a key back from the guest (`readBack`, for a key a
service generates on first boot); `hooks.after_readback` then hands it to whatever consumes it. **A same-identity
container** can have a **launch hook**: a script from `launch-hooks/` run as root on its node, with its VMID, after
every launch or refresh starts it and before its health check, for credentials only the cluster may hold.

**A container made with `pct create`** (a launch, and the build's test container) gets the image's own `/etc/shadow`,
`/etc/crontab` and `/etc/cron.d` files back before its first start: Proxmox's create dates root's (locked) password
entry that day and randomises the minutes of root's cron entries, which would show as drift from the image's baseline.
The shadow file only if root's entry in the image is `*`, as Proxmox writes it: with any other, Proxmox's stays and an
audit reports it, so an image that sets a root password never unlocks root through this. Only the files the image has,
at those paths (not in `/etc/cron.d`'s subdirectories), extracted from the image file on the node as the container's
mapped root, so they're root's with the image's modes (`instance.restore_etc`), and only into real directories (a
symlink there is refused); a launch whose write-back fails is parked like any failed launch. A same-identity refresh
extracts the image itself, with no create, so its files are already the image's. The trade-off: every guest from one
image runs root's cron entries (`cron.hourly`, `cron.daily` and the rest) at the same minutes, the ones Proxmox picked
for the build container, so the spread Proxmox gives the containers on one node is lost; an image is rebuilt often
enough that they move with it.

## Instance refresh

When a newer image of a guest's recipe (or its `pin`) is on its node, the guest is due for refresh in its window.
Four strategies:

| Strategy | Kinds | How | Use for |
|---|---|---|---|
| `two-slots` | VM | A blue/green pair of VMIDs. The new guest starts in the free slot; once healthy, the old one stops and is kept for rollback. Needs DHCP and a MAC per slot (`network.macs`). A `dataVolume` is handed over: the old slot stops, the volume moves to the new one, which starts with it (down for the two slots' shutdowns, a few seconds' move, and the new slot's boot and health check; [tree.md](tree.md#a-two-slots-data-volume)) | Guests whose clients follow a name, not a MAC |
| `same-identity` | VM, container | Swap the root disk (VM) or root filesystem (container) in place, keeping VMID, MAC, HA, replication and data volume. If the new root fails its health check, the old one is put back | Gateways and anything addressed by its identity |
| `warm-pool` | VM | N disposable workers, each snapshotted `clean` after launch, handed out and rolled back by a dispatcher you run; refreshed one at a time so the pool never empties | Short-lived, untrusted jobs |
| `template` | VM | A template VM on each node the launch template lists in `templates` (two VMIDs used in turn), for linked clones made by something else (a CI runner manager, say) | Ephemeral runners |

```mermaid
flowchart TD
  A["due: a newer image in the window"] --> V{"image file is<br/>the published one?"}
  V -->|no| H["refused, held<br/>guest keeps running"]
  V -->|yes| M["marker written (same-identity)"]
  M --> S["stop, new root disk or filesystem,<br/>start, launch steps"]
  S --> HC{"health check"}
  HC -->|pass| OK["new root kept;<br/>old one kept for rollback"]
  HC -->|fail| PB["old root put back, started;<br/>held"]
  S -->|"killed mid-swap"| RS["next run: put back<br/>from the marker first"]
```

A refresh by name, or the scheduled run in the guest's window, of a container on its target image, when only its cores,
memory, swap or CPU weight differ:

```mermaid
flowchart TD
  D["only cores, memory, swap or<br/>CPU weight differ,<br/>no swap due"] --> U{"uses more than<br/>the new limit?"}
  U -->|yes| R["refused,<br/>nothing changed"]
  U -->|no| SET["set on the running container"]
  SET --> RB{"in effect in its cgroup,<br/>health check passes?"}
  RB -->|yes| DONE["✅ no restart,<br/>drift gone"]
  RB -->|no| BACK["old values set and<br/>read back; ❌, and the<br/>scheduled run leaves it"]
```

How a refresh fails:

- **Held.** A two-slots or same-identity refresh that fails its health check, its sshd's host key check, data volume,
  launch command, launch hook, handover or image check is held: not retried until a newer target image arrives, the
  launch template or its hook script changes, or you run `pvebakery refresh <name>`. A host key the node itself can't
  make or read isn't held: it fails before anything is changed, at every run until it's put right. A first launch
  whose new guest fails isn't held (a refused image file is), nor is a two-slots refresh whose new slot fails before
  any handover while no slot was running: the next run tries again.
- **Resumed.** A same-identity swap cut off mid-way (a kill, a node reboot) leaves a marker in the cluster state; the
  next run puts the old root back before anything else. A VM's import of its new root that takes over 15 minutes is
  stopped on the VM's node with all it started (coreutils' `timeout`), and the same run puts the old root back; the ❌
  names the half-made volume, which pvebakery doesn't delete. A stop of the run waits for the import to end first, and
  a Ctrl-C is ignored until then. A two-slots refresh is reconciled from what's running (with
  neither slot running, from the active slot in `guests.json`), and one cut off while handing its data volume over has a
  marker too: the next run keeps the volume on the new slot if it has it and passes its whole health check there, or
  else puts it back on the old slot, first ([tree.md](tree.md#a-two-slots-data-volume)).
- **Drift.** A difference between a guest's configuration and its launch template is warned about daily, and applied at
  the next refresh, or now with `pvebakery refresh <name>`, which also applies a changed or removed secret. That's a
  swap onto the same image, except for a container that differs only in cores, memory, swap or CPU weight: those are set
  while it runs (`resize.resize_ct`), read back from its cgroup and followed by its health check, with the old values
  put back if either fails ([tree.md](tree.md#a-containers-size)). The scheduled run does that too
  (`resize.resize_scheduled`), last in an up-to-date guest's pass: after the rotation check, since a rotation's swap
  applies the sizes itself (one that fails is followed by a ⚠️ if they still differ, `launch.rotation_left_size`), and
  never in a build's refreshes. Every resize has an entry in `holds.json` under a key of its own (`size:<guest>`: the
  image, the launch template's hash, the step, the old sizes and the cgroup limits it had), written before the set and
  removed when it ends well or changed nothing. One that failed once anything had changed keeps it, with the step that
  failed, and the scheduled run doesn't try it again until the image or the template changes. It isn't a hold on the
  guest: the up-to-date pass still runs, and a failed rotation's entry is neither replaced nor cleared by it. That pass
  ends the entry of a container that has its template's sizes (`resize.settle`), after a health check if the run was
  killed or the put-back failed; while a new image's swap is held or waits, that's done too. A set that Proxmox refused
  may have changed some of the cgroup's limits before its error (never the config), so those are compared with what they
  were. They can't be set back: Proxmox drops a value equal to the config's before it reaches the cgroup. Setting
  another value first would do it, but it would leave a size nobody asked for in the config if the run died in between,
  for a failure that should hardly ever happen. So it's reported as not put back, with the commands to do it by hand
  (`resize.limits_left`).
- **Busy.** A guest with an `idleCheck` is asked, in its running guest (the agent, or `pct exec`; a two-slots guest's
  every running slot), before a refresh changes it: after the refusals every strategy shares (the template's node
  offline, the image not cached there, its root disk's size not known) and a two-slots VM's image check on the
  template's node, before the rest of a strategy's own (a same-identity VM's image check on the node it's on, say): a
  refresh that one of those later refuses may already have counted a busy window. Exit 0: the refresh goes ahead.
  Anything else, an agent error or a check that hangs included, is busy: nothing is touched, and the next window tries
  again. A two-slots guest with a `dataVolume` is asked again shortly before its handover stops the old slot; busy
  then, the old slot keeps running, but the idle slot's rollback copy is already gone and the new slot is kept
  stopped, made again at the next window. Each window it waits is counted in `idle.json` beside `holds.json` (two runs
  under 12 hours apart are one window: the daily timer runs twice a night); from `maxSkips` windows on (default 7) a
  ⚠️ a day says so, and it's still never forced, because cutting off whatever the guest was doing is the operator's
  call: `pvebakery refresh --force <name>` skips the check. Setting a container's size while it runs interrupts
  nothing and doesn't ask. A refresh asked for by name without `--force` still asks, and counts nothing. The count
  ends when the guest is refreshed or found up to date. A guest that isn't running, or a first launch, has nothing to
  interrupt and isn't asked.

## State and coordination

```mermaid
flowchart LR
  subgraph cluster["cluster filesystem (/etc/pve/priv, root-only, needs quorum)"]
    ST["state.dir: last build per pipeline,<br/>guests, holds, idle counts,<br/>back-offs, run.json,<br/>waiting.json"]
    RC["state.records: per-recipe records"]
    SE["secrets.dir"]
  end
  subgraph node["each node: storage.dataset"]
    STO["store: images, parents,<br/>cloud-init user data"]
    LIB["lib: manifests, baselines,<br/>the locks"]
    LOG["log: build logs (the build node's)"]
  end
```

State is JSON in the cluster filesystem: the same on every node, root-only, and written only with quorum, so a node
cut off from the cluster changes nothing. Images, manifests and baselines are copied to every online node's dataset, so
any node can become the runner and know every published image; one that was offline for a build and becomes the runner
before it's caught up prunes and refreshes nothing of that recipe until it is
([a runner whose manifests are behind](#a-runner-whose-manifests-are-behind)). Build logs stay on the node that built.

**Only one node runs at a time.** The runner is chosen by a rule in the site config: a fixed node (`runner.node`),
or a command (`runner.check`) that answers "this node", "not this node" or "can't tell" (which counts as no, and
alerts: so does a check program missing from the node). With neither, no node runs builds, distribution or
refreshes. Each job also takes a lock on its node and an entry in a cluster-wide run record (`run.json`), so a node
that became the runner while the old one was still busy starts nothing that would clash with what still runs there.

<a id="one-image-job-at-a-time"></a>

### Which jobs run side by side

A guest's refresh can run while an image builds. Two jobs that change the images or the guests can't run together, and
nor can two builds, unless the site sets [`jobs.max_builds`](config.md#jobs) above 1: then up to that many builds of
different recipes do. There are two kinds of lock:

| Lock | Held by | Protects |
|---|---|---|
| **Build** | A build, for its whole run: one of `jobs.max_builds` slots, and its recipe | The number of builds at a time, and a recipe's build number |
| **Library** | A refresh, `distribute` and `restore-image`, for their whole run; a build from when it publishes to its end | Images, manifests, baselines, the recycle bin, the per-recipe records, every guest and its records |

```mermaid
flowchart LR
  subgraph B["a build slot, one build per recipe"]
    B1["build, test"] --> B2["waits for<br/>the library"]
    subgraph L["library lock"]
      B3["publish, record, copy,<br/>prune, own guests"]
    end
    B2 --> B3
  end
  R["refresh, distribute,<br/>restore-image"] -->|"hold it too,<br/>before or after"| L
```

These are pvebakery's own rules, not a Proxmox VE limit. Each lock is a file lock on the node (`library.lock`;
`build-1.lock`, `build-2.lock` and so on for the slots, and `recipe-<name>.lock`; all freed with the process) and an
entry in the cluster-wide `run.json`, so it holds whichever node a job starts on.

**Beside an older release,** after an upgrade or a rollback, two more locks are held shared. Every job holds `run.lock`,
which v0.14.0 and earlier take exclusively for any job, so their jobs and these never overlap on a node. Every build
holds `build.lock`, which a build of v0.15.0 takes exclusively, so it never runs beside one of these: its clean-up takes
every instance with the build tag, and everything in staging, for a leftover. On two nodes, `run.json` keeps them apart.

**One build at a time by default**, because builds compete with each other, and with the guests, for the build node's
CPU, memory and disk. With `jobs.max_builds` above 1, builds of different recipes run side by side. Two builds of one
recipe never do: they would use the same build number.

**What a build made is marked as its own.** Each build and test instance has a line `pvebakery-owner: <node> <boot ID>
<PID> <process start> <time>` in its notes, and each build has its own directory in staging, named the same way
(`run_…`). A build starts by clearing what builds that were cut off left: the instances with pvebakery's build tag in
its own `vmidRange`, on the build node and the runner, and the directories in staging. It goes by the owner:

| The owner | What happens |
|---|---|
| Its process is gone, or its node has restarted | Destroyed, or deleted |
| It still runs | Left alone |
| Its node is offline or can't say | Left alone, however old, with an alert once a day: check it by hand |
| The line can't be read, or there are two | Left alone, with an alert once a day: check it by hand |
| There is none (made by v0.15.0 or older) | Destroyed, unless a job of such a release may be running |

The owner, the tag and the name (`naming.instance_prefix`) are read again right before each destroy, also when a build
cleans up after itself, so a guest that took the VMID meanwhile is left alone. So is one with the tag but another name,
a clone of an instance or one from before the prefix was changed, with an alert once a day. While Proxmox creates a
guest it has no tags, name or notes yet, just `lock: create` and a `meta` line of Proxmox's own: one cut off just then
is left alone too, and named in the log of each build that uses the range. Don't edit the notes of a build instance you
keep for a look (`terminateOnFailure: false`): the next build destroys it as before, once the build that made it has
ended.

**What a build keeps for itself.** Its `run.json` entry has, each checked and written in one step under the mutex below:

- **A VMID** of its range, for the instance it's about to make. If a guest made outside pvebakery takes it first, the
  build leaves that guest alone and tries another, three VMIDs in all.
- **Disk space** in pvebakery's storage: twice the recipe's `rootDiskGiB` on the build node, and `rootDiskGiB` on the
  runner when that's another node. `distribute`, `restore-image` and other builds leave it free, on top of the 10 GiB
  margin. The storage that holds the instances' disks (`storage.disk`) isn't checked, as before.
- **Memory**, the infrastructure's `memoryMiB`, on the build node. It's compared with what the node has available only
  when another build keeps some there, so not for a build that goes to a runner where none does. ZFS's cache counts as used, so the figure is on the low side.

A build that finds too little room beside another one waits up to 30 minutes for it, holding none of these meanwhile.
Then it stops with a routine notification, isn't recorded as a failed build, and goes back in line in its old place: its
unit is started again when one of those builds ends, or by the next daily run. With no other build in the way, too
little disk space is a failure at once, as it always was. What a running build has used already is counted twice, as
used and as kept, so there may be fewer builds at once than would just fit.

**When a build publishes.** Once its image is tested, the build waits for a refresh, `distribute` or `restore-image` to
end: until `jobs.max_minutes` have passed since it began, and at least 30 minutes. A refresh that starts meanwhile on
that node lets it go first. If it never gets the library, or is stopped while it waits, it publishes and records
nothing, and the next run builds again. If its image was ready within `jobs.max_minutes` (not counting a wait for room
beside another build), its unit has at least an hour left after the longest wait, to copy the image and refresh its
guests; a build that took longer may have less. With the library held:

- It reads the tree again. A refresh may have applied a newer one while it built, and pruning and refreshing its guests
  by the older one would undo that. If the tree no longer passes its checks, it publishes and copies its image, prunes
  and refreshes nothing, and alerts.
- If its node is no longer the runner, it does the same without the alert, and the new runner's next refresh does the
  rest.
- If `state.json` has another result for its pipeline than when it began, or its own entry in `run.json` is gone, it
  publishes and records nothing and says so in a routine notification. That's a node that was cut off from the cluster:
  the others carry on without it, so another build may have used the same build number.

**Its parent image** is the one library file a build uses before then. It writes the parent's name in its `run.json`
entry before it looks whether the file is there, and the lifecycle deletes a parent only after checking those entries,
both under the mutex below. So a parent is either kept, or gone before the build looks, and then downloaded. Of two
builds with the same parent on one node, the later waits for the earlier one's download. A parent whose checksum is
wrong is deleted, unless another running build has already found it right.

**Shared state files.** Builds, refreshes and the daily run write some of the same files, `state.json`, `daily.json`,
`parents.json`, `waiting.json` and `run.json`. Each change is made under one mutex for the whole cluster, usually held
for well under a second: it reads the file again and writes back only what it changed. The lifecycle also holds it while
a node deletes an old parent image, and a build while it deletes a parent whose checksum is wrong, for up to 30 seconds.
The mutex is a directory in `/etc/pve/priv/lock`, Proxmox VE's own way of locking (its `cfs_lock`): only one node can
make it, and none can without quorum. One left by a holder that died goes when the next job wants it: Proxmox VE removes
it once another process asks and it hasn't changed for 120 s. A holder writes nothing once it has had it for 60 s, and
then leaves the directory to expire, as it may be another node's by then.

**Is a job still running?** `run.json` has an entry for each job, with its process. One on another node is asked about
over the cluster's root SSH, so a job that was killed stops counting at once. A node that can't answer keeps its job's
entry until the job's unit limits have passed (`jobs.max_minutes`, plus a build's two 30-minute waits (three with
`jobs.max_builds` above 1), an hour to publish, and the units' stop limit). A job on a node that the cluster has down
doesn't hold up the others, once the node has stayed down for 30 seconds and doesn't answer. Down is by the cluster's
membership (`/cluster/status`), not by the status Proxmox VE's node list shows: that one also goes when a node's
`pvestatd` hangs, with its jobs still running.

The 30 seconds are for a restart of `pve-cluster`, as a package update does. The membership is of Proxmox VE's cluster
filesystem, so the node leaves it for a few seconds with its jobs running, and asking can't tell that from a node that's
off: SSH to a node needs its `/etc/pve`, where root's authorized keys are, and that's gone meanwhile. A node that comes
back in time is asked again. When the membership can't be read, every job holds. A `run.json` that can't be read counts
as a job.

What a job does when another holds its lock:

| Job | Waits for | If it's taken |
|---|---|---|
| Build | A free slot, and any build of its recipe | Waits up to 30 minutes, then exits 1 without starting, its place in line kept. It notifies (`info`) with the holder's name, and isn't recorded as a failed build, so there's no back-off |
| Refresh | The library | The same |
| `distribute` | The library | Exits 0: a build or refresh distributes when it's done |
| `restore-image` | The library | Exits 1 at once: run it again when the other job is done |

Waiting jobs get the lock in the order they came, and one that gave up is started again when the lock frees,
if its unit can repeat it ([waiting for the run lock](#waiting-for-the-run-lock)).

**Several builds that are ready to publish** at once do so in the order they became ready. A refresh lets them go first,
but only until it has waited 30 minutes: then it has the next turn, so neither can keep the other out.

The wait is only for a job on the same node (a build about to publish waits for one on any). When `run.json` shows a
job on another node that holds the lock, a build or refresh gives up at once, with the same notification, and keeps its
place in line.

## Schedules and notifications

`install.sh` writes the units (`pvebakery units`), their timers in the site's `timezone` (else each node's own): the
daily timer at 02:15 and 03:00 (resolve sources, start due builds, warn on stale images and unreachable or unverified
sources, refresh due guests, read each node's release), the weekly
summary on Mondays at 09:00 (each pipeline's image, its age and resolved versions, each guest's image, and any node
on another pvebakery release), and a template unit per pipeline build plus one for the refresh run, which the daily
run starts. Every node runs the timers; each node that isn't the runner exits quietly.

### Waiting for the run lock

A build or a refresh that finds its lock taken joins a line, `waiting.json` in the cluster's state, and the lock goes to
the jobs in the order they came. Builds and refreshes wait for different locks, so each waits only behind its own kind.
With `jobs.max_builds` above 1, a build goes once a slot is left after the builds ahead of it, and one whose recipe is
building already doesn't hold up those behind it. Among the refreshes, the scheduled one goes before those of guests by
name while the `refreshWindow` of any enabled guest is open.

```mermaid
flowchart LR
  J[build or refresh] --> L{lock free, and<br/>first in line?}
  L -->|yes| R[runs, leaves the line] --> F[frees the lock]
  L -->|no| W[waits in line,<br/>up to 30 minutes] --> L
  W -->|30 minutes up| G[exits 1, notifies,<br/>keeps its place]
  F -->|starts its unit again| G
  G --> L
```

- **A job that gave up is started again when the lock frees**, in its old place. The job that frees the lock starts
  the unit of every job that waited for it (`systemctl restart`), and each waits its turn. The notification comes each
  time one gives up.
- **The daily run starts what nothing else did:** a job whose node restarted while it waited, one that waited on a
  node that's no longer the runner, one that gave up behind a job that was killed before it could start it, or one
  whose unit was started again but exited before it joined the line (a storage or tree problem, say). It also
  drops a build that is no longer due (up to date, or its pipeline disabled or gone), and leaves one whose source is
  unreachable in line.
- **A runner change doesn't run one twice.** A job that waited checks, once it has the lock, that its place is still
  its own and that its node is still the runner. If not, it exits and leaves the job to the node or process that has
  taken it over.
- **Stopping one:** `systemctl stop` on a waiting unit, or Ctrl-C on one run by hand, takes it out of the line. A stop
  because the node is shutting down doesn't.
- **What isn't started again:** a refresh of guests by name, and a run with another `--root` or `--state`, because no
  unit does the same. They hold a place only while they wait. Nor is a job that gave up waiting for the same job: a
  full `pvebakery refresh` asked for while one runs, say. To apply a change made since that one started, run it again.
- **One case that does run twice:** a build started by hand in the seconds between the lock freeing and its unit, just
  started again, joining the line. The unit then builds it once more.
- `pvebakery run --dry-run` and the weekly summary show each waiting job, "waiting for the lock since …", and each
  one that runs, "running since …".
- When `run.json` shows a job on another node that holds the lock, a build or a refresh gives up at once and keeps its
  place, for the runner's next job to finish or its daily run.

### Release skew

A node can be left on another pvebakery release than the rest, most often one that was offline while a release was
installed. The runner's daily run reads every other node's installed release the way `install-nodes` does: `cat` of
its `/usr/local/lib/pvebakery/current/VERSION` over the cluster's root SSH, with the host keys the cluster pins. It
records what it found in `daily.json` (in `/etc/pve/priv`), and the weekly summary names each node not on the
runner's release, with the fix:

```text
• pvebakery release skew: node3 unreachable (offline), not the runner's 1.4.0 (checked 2026-12-14T16:15Z): once it's back, pvebakery install-nodes node3
• pvebakery release skew: node4 on 1.3.2, not the runner's 1.4.0 (checked 2026-12-14T16:15Z): pvebakery install-nodes node4
```

With every node on the runner's release it's one line, `• pvebakery 1.4.0 on every node`. An offline node, or one
online that doesn't answer over SSH, is "unreachable", never a guess at what it has; one whose answer isn't a release
(`X.Y.Z`, or none installed) is "release unreadable", with the start of what it said; a node on a newer release than
the runner's names the runner's upgrade from that node as the fix (`pvebakery install-nodes <runner>`, run there), as
`install-nodes` downgrades only when asked to roll back. The line names the other fix too, for a rollback that missed
that node: the newer release's `install.sh --rollback <runner's> --this-node`, run there
([Rolling back](install.md#rolling-back)). A runner whose own release can't be read says so, in one line, rather than
call every node skewed.

It reads each node live rather than a file each node writes, because a node's own record goes stale exactly when it
matters: it says what the node had when it last wrote, not what it has. Without quorum the reads still work (SSH, and
the host keys in `/etc/pve/nodes`, which stay readable), but `daily.json` can't be written, so the daily run fails
(as it always has without quorum) and the summary shows the last check that was recorded, with its time.

Skew is reported, never acted on: it doesn't fail the daily run, alert, or hold a build, and a skewed node can still
be or become the runner (`runner.node` or `runner.check`). That node's own daily run then compares the others with its release, so the
summary names the rest; and a summary whose record came from a runner on another release says so rather than compare
the wrong two.

Notifications go through one interface with two levels (`info` and `alert`) and a backend: `none` (the default: the
journal only), `slack` (webhooks), or `command` (JSON on stdin, for anything else). The journal always has every
event, whatever the backend: each notification is printed on stderr too. Errors, warnings and the summary lines a caller
can grep start with `naming.log_prefix`.

## Why not ...

- **Packer.** Packer builds an image; pvebakery also tests it, distributes it, keeps a lifecycle and refreshes the
  guests that run it. The comparison below, then where Packer is the better choice.
- **Ansible against running guests.** That is patching in place, which is what drifts.
- **A controller VM or a database.** One more thing to back up, secure and keep up. The cluster filesystem is
  already replicated, quorate and root-only.

### Packer and pvebakery

Packer's Proxmox plugin has two builders: `proxmox-iso` installs a VM from an ISO, and `proxmox-clone` starts from
an existing VM template. Either runs its provisioners in the VM and then converts it to a template (or not, with
`skip_convert_to_template`); in the plugin's words, "it is up to you to use it or delete it". What each does,
from the plugin's documentation and pvebakery's code:

| | Packer (`proxmox-iso`, `proxmox-clone`) | pvebakery |
|---|---|---|
| Build | A VM from an ISO or a template, provisioners (shell, file, or a configuration-management tool), then a template | A VM or container from a Debian 13, Ubuntu 24.04 or 26.04, AlmaLinux 10, Rocky Linux 10 or Alpine parent, hashed against its index at every build; `apt full-upgrade`, each component's `build` and `validate` phases, a seal, an integrity baseline of the sealed system, then an export to a file |
| Test | Whatever you run as provisioners, inside the build VM | A fresh instance from the *exported* file, not the build instance: each component's `test` phase and the launch templates' `baked` health checks must pass before the image is published; a CVE scan (the parent's scanner: `debsecan` for Debian, `oscap` with Canonical's OVAL for Ubuntu) is recorded, as unknown when it can't tell |
| Containers | No LXC builder; VMs only | `kind: lxc` recipes, built with `pct` and exported as `.tar.zst` |
| Distribution | A template on the node it was built on, usable from other nodes only if its disk is on shared storage | Copied to every online node over the cluster's root SSH, checksum checked on arrival; no shared storage assumed |
| Lifecycle | Yours | Each node keeps the newest N images per recipe (5 unless set) and of each parent (none `cache` recorded of one no recipe names); an image a guest is pinned to or still runs is never pruned; a pruned one waits in the runner's recycle bin for `recycleDays` (default 7) |
| Guests | Out of scope: clone or deploy the template with something else | Launch templates and four refresh strategies: `two-slots`, `same-identity` (the old root put back if the new one fails), `warm-pool` and `template` |
| Failures | The build fails; rerun it | A failed build isn't retried with the same inputs (one cut short by its node shutting down is); a failed two-slots or same-identity refresh is held until the image, the launch template or its hook changes; a same-identity swap cut off mid-way is put back on the next run; drift from a launch template is reported daily, and a container's size put right |
| When it runs | When you or your CI runs it | A daily timer: due on a new recipe version or the newest image older than `maxAgeDays`, and (with `startCondition: dependency-updates-available`) a new parent or source version or a security fix for a package in the image, from its parent's security index |
| Provenance | The `manifest` post-processor lists the artifacts built | Each image's manifest: parent version and checksum, resolved source versions, components with their parameters and file checksums, package list, pvebakery's release (its `VERSION`) and the tree's git commit (from a `COMMIT` file at the tree's root, when there is one), CVE counts or unknown, baseline. A published image is never replaced |
| Runs on | Any machine that reaches the Proxmox API, with a user's password or an API token | The nodes themselves, as root: Python 3 and PyYAML, systemd timers, state in the cluster filesystem. No controller, database or API token |
| Build steps | HCL or JSON templates, with Packer's provisioners | Components in a subset of AWSTOE's format, as EC2 Image Builder uses |

**Where Packer is the better choice:**

- **More than Proxmox VE.** Packer builds "identical machine images for multiple platforms from a single source
  configuration", through a plugin per platform. pvebakery builds for one Proxmox VE cluster, from Debian 13, Ubuntu
  24.04 or 26.04 LTS, AlmaLinux 10, Rocky Linux 10 or Alpine, amd64 only.
- **Maturity and ecosystem.** Packer is long established and widely used, with many plugins and provisioners and
  a large community. pvebakery is new and early.
- **Where it runs.** Packer runs from any machine that reaches the Proxmox API, as a Proxmox user or API token
  with the permissions you give it. pvebakery is installed on every node and runs there as root.

If you only want a golden template to clone by hand or from Terraform, Packer is simpler.
