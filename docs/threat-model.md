# Threat model

pvebakery builds the images a Proxmox VE cluster's guests boot from, and replaces running guests with them. It runs as
root on the nodes, downloads from the network, and writes secrets into guests. This page says what it trusts, what
it defends against, what it doesn't, and what is left over. The mechanisms are in [design.md](design.md). Each
mitigation names the code that implements it (`lib/pvebakery/<module>.py`, function); this page was checked against
that code for the first release.

## Summary

| | |
|---|---|
| **Protects against** | A tampered parent image; an image that fails its tests reaching guests; a file in the image storage that pvebakery didn't publish reaching a guest; a refresh that leaves a guest broken; secrets ending up in images; two nodes acting on the same state at once |
| **Does not protect against** | Anyone who can write the tree, the site config or the image storage, or set tags on guests; root on any node; a compromised upstream that publishes a malicious release *with* valid checksums and signatures; what your own components download and run |
| **Main guarantee** | An image is published only if a fresh instance from the exported artefact passed its tests and health checks, and its parent matched the upstream's checksum. A guest is made or refreshed only from a file whose sha512 is its published manifest's, and a two-slots or same-identity guest is put back if the new one fails its health check |

## Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| The tree (components, recipes, pipelines, launch templates, launch hooks) | A checkout on every node (`tree`) | It is code that runs as root: in build instances, in guests, and (launch hooks, `githubRunner.app`'s helper) on the nodes |
| The site config (`pvebakery.yaml`) | The cluster filesystem (`/etc/pve/pvebakery/pvebakery.yaml` by default; readable by the `www-data` group, so it holds no secret), or a per-node `/etc/pvebakery/pvebakery.yaml` from older installs | Says where things are stored, which commands run as hooks and as secret sources, where notifications go, and which upstream repositories and apt indexes (`sources`) builds take versions and checksums from |
| Secrets for guests | `secrets.dir` (by default in `/etc/pve/priv`, root-only, the cluster filesystem) | Credentials the guests need |
| The secret fingerprint key | `<state.records>/sources/.fingerprint-key`, root-only, the cluster filesystem | Keys the fingerprints in `guests.json`: with it, a fingerprint of a weak secret can be guessed offline; without it, it can't |
| A secret source's credential | `/etc/pve/priv/pvebakery/sources/` by convention, root-only; deliberately outside `secrets.dir`, so no template can push it into a guest (the config is refused if a source's words name a path in `secrets.dir`: a guard against mistakes, not a boundary). `secret-source set-credential` writes it there only, from a prompt that doesn't echo or from stdin, never from its command line, and never prints it; `secret-source check` opens it to see that it's there, never reads it (an AWS config file only for its `credential_process` paths), and runs only AWS's own `aws_signing_helper` from it, for its version | A service account token, certificate or role secret: it reaches whatever the manager account can read, and works off the cluster too |
| The secret-source wrappers and provider CLIs | `install.sh` puts the reference wrappers in `/usr/local/sbin` on every node (root's, 0755), replacing only a file it wrote or a release shipped; the provider CLIs (`op`, the AWS CLI, `aws_signing_helper`) are installed by the administrator, or `op` by `install.sh --with-op` from 1Password's apt repository, its signing key pinned to the fingerprint 1Password publishes | They run as root with the source's credential: a changed wrapper or CLI can read every secret the credential reaches |
| The Slack webhook files | `notify.slack.dir` | Anyone with them can post as pvebakery |
| Images, manifests, baselines | Every node's dataset (`storage.dataset`: `store`, `lib`) | What every guest boots from, and what it's checked against |
| State (guests, holds, back-offs, run record) | `state.dir`, the cluster filesystem, root-only | Decides what is refreshed and what is left alone |
| Running guests | The cluster | The point of all this |

pvebakery doesn't check the owner or mode of the config, the tree, `secrets.dir` or the webhook files: keeping them
root's, and the secrets and webhooks 0600, is the site's job.

## Actors and trust

| Actor | Trusted? | Holds |
|---|---|---|
| Administrator (writes the tree and the config) | Yes | Root on the nodes; commit access to the tree |
| Proxmox VE nodes, their root, and the cluster filesystem | Yes, fully | Everything |
| Anyone who can write the pvebakery storage or set tags on guests (a Proxmox user with those rights) | Yes, in effect: see residual risks | Files in the image store; the tags pvebakery recognises its own by |
| Upstream mirrors and release hosts | **No** for the bytes they serve; yes for the checksums they publish, which pvebakery checks against the distribution's pinned key where it signs them (Ubuntu's, AlmaLinux's, Rocky Linux's; Alpine signs its cloud image itself; Debian's rest on HTTPS alone), and the signatures Proxmox checks | Parent images, packages, releases |
| The network between nodes and upstream | **No** | Everything in transit |
| Build and test instances | **No** once components run in them | What the build gives them; the test instance also gets the pipeline's `testSecrets` (files, or values read from a secret source) |
| Guests | **No** | Their own secrets and files, a GitHub runner's one-hour registration token, a warm-pool worker's dispatcher key |
| Notification endpoints | Trusted to deliver; not to keep secrets | Event text, which can include the tail of a failing command's output |

## Trust boundaries

```mermaid
flowchart LR
  subgraph trusted["trusted: root on the nodes"]
    TR["tree + site config"]
    RU["runner node"]
    ST["image storage<br/>(every node)"]
    CS["cluster filesystem<br/>state, secrets"]
  end
  subgraph upstream["untrusted: upstream and network"]
    DEB["Debian, Ubuntu, AlmaLinux, Rocky Linux and Alpine cloud images<br/>SHA512SUMS (HTTPS); SHA256SUMS, CHECKSUM<br/>(HTTPS, signature by the pinned key);<br/>Alpine's image (signature by the pinned key)"]
    PVE["Proxmox templates<br/>signed index (pveam)"]
    SRC["apt indexes,<br/>GitHub releases"]
  end
  subgraph instances["untrusted once components run"]
    BI["build instance"]
    TI["test instance"]
  end
  G["guests (untrusted)"]
  TR --> RU
  DEB -->|"sha512 or sha256 checked<br/>at download and each build"| ST
  PVE -->|"signature (pveam),<br/>sha512 each build"| ST
  SRC -->|"versions only;<br/>the component checks downloads"| BI
  ST --> BI
  RU --> BI
  BI -->|"export (data, read as<br/>the container's mapped root)"| TI
  TI -->|"passed: published"| ST
  ST -->|"sha512 = manifest's,<br/>checked before import"| G
  CS -->|"secrets at launch"| G
  G -.->|"read-back keys, output:<br/>data, bounded"| RU
```

## Attacker capabilities

### A1. Controls an upstream mirror, or the network to it

Can serve different bytes. **Mitigation:**

- A VM parent's checksum comes from its upstream's checksum file over HTTPS (`upstream.resolve_parent`): Debian's
  `SHA512SUMS` from `cloud.debian.org`, Ubuntu's `SHA256SUMS` from `cloud-images.ubuntu.com`, AlmaLinux's `CHECKSUM`
  from `repo.almalinux.org`, Rocky Linux's `CHECKSUM` from `dl.rockylinux.org`, Alpine's per-image `<image>.sha512`
  from `dl-cdn.alpinelinux.org`. Proxmox checks the download against it (`parents.cache_parent`: `download-url
  --checksum`, with the parent's algorithm).
- pvebakery's own fetches never follow a redirect from HTTPS to anything else (`upstream.HttpsStays`), so what rests
  on HTTPS below isn't handed on over plain HTTP. A node's image download is Proxmox's (`download-url`), which may
  follow one; its bytes are checked against the digest. Nor do they take an unlimited answer: at most 256 MiB of one
  response and 256 MiB of a decompressed security index (`upstream.FETCH_MAX`, `integrity.PACKAGES_MAX`), many times
  today's sizes, so a mirror can't exhaust the runner's memory with an endless or highly compressed file.
- Ubuntu's, AlmaLinux's and Rocky Linux's checksum files are signed, and used only once the signature checks out
  (`upstream.verify_signed`): Ubuntu's `SHA256SUMS.gpg` by Canonical's cloud image key, AlmaLinux's `CHECKSUM.asc` by
  the AlmaLinux 10 key, Rocky Linux's `CHECKSUM.asc` by the Rocky Linux 10 release key, each a detached signature. `sqv`
  (Sequoia's verifier, which apt and `pveam` use on Proxmox VE
  9) checks it against a keyring shipped in `lib/pvebakery/keys/` that must hold the one key whose fingerprint the
  parent pins (`parentdefs`, `signer`), and must name that key as the signer. A missing or bad signature (or `sqv`
  missing) fails the parent (`upstream.Unverified`): the cache keeps the builds it has, no build takes a digest from
  that file, and the daily run warns "unverified" on the first failure, not after `warn.source_down_days`. So a
  mirror or TLS interception that swaps an image and its checksum file is caught for these three; it would need the
  distribution's signing key.
- Alpine signs its cloud image itself, not a checksum file: `<image>.asc`, a detached signature over the image by the
  cloud images' key (`F26ADFADBAE702EF7AF637459DA7EF23BFFCDF22`, pinned from alpinelinux.org/cloud), beside a
  `<image>.sha512` that's a bare digest. So before any node downloads a new build, the runner fetches the image
  itself into its own lib directory and checks that it hashes to that digest and that `sqv` verifies the signature
  over it by the pinned key (`upstream.verify_signed_image`, from `parents.cache_parent`, once per build in a run,
  a refusal standing for the rest of the run);
  only then does a node's `download-url` fetch it, checked against the same digest, so the bytes a node accepts are
  the bytes the key signed. A missing or bad signature, or an image that isn't its `.sha512`'s, fails that node's
  download (`upstream.Unverified`) and nothing is downloaded; unlike a bad checksum file's signature it isn't seen
  until a download is due, so it's reported as that parent's failed cache step and build setup, not as the daily
  run's "unverified" warning. Fetching the image costs the runner one more download of it (172 MB for 3.25.1).
- Debian publishes no signature beside its cloud images' `SHA512SUMS`: its trust is HTTPS to `cloud.debian.org`
  alone. What's left: whoever can serve `cloud.debian.org` a valid certificate (a mis-issued one, a compromised
  mirror behind it) can pick the Debian parent.
- A signature proves who signed a checksum file, not that it's the newest: replaying an older signed folder or
  `CHECKSUM` can hold a parent at an older signed build (never pick an unsigned one), as for `pveam`'s index.
- The checksum file and its signature are two requests: one that lands while the upstream publishes a new build (most
  likely AlmaLinux's or Rocky Linux's single `CHECKSUM`) can fetch a new file with the old signature. That fails like a
  bad signature,
  failing closed: the cache keeps what it has and a build fails at setup; the next run fetches the pair again. It
  warns as one too, a false alarm the next run clears. So does a run that finds the checksum file but no signature
  beside it (HTTP 404), as an upstream that uploads the checksum file before its signature serves for a moment: it
  warns "unverified" the same day, and a signature still missing on the next run is no longer that window. Any other
  4xx for the signature counts the same, but 408, 425 and 429, which ask to come back later. Those and a 5xx are an
  outage, so a mirror that answers with one can hold a parent at its cached build until `warn.source_down_days` warns.
- A container parent's version and sha512 come from the node's own template index, whose signature `pveam update`
  checked (`upstream.resolve_parent`, `parse_pve_template`), and `pveam` checks the download against that index.
- Every build hashes the cached parent again before using it, with its upstream's algorithm, whoever put it there; a
  mismatch is deleted and the build backs off (`pipeline.build`).
- The security indexes (Debian's on `deb.debian.org`, Ubuntu's `main` and `universe` on `security.ubuntu.com`,
  AlmaLinux's BaseOS and AppStream `updateinfo` on `repo.almalinux.org`, Rocky Linux's on `dl.rockylinux.org`, each
  checked against the sha256 its
  unsigned `repomd.xml` gives) are read over HTTPS and only make pipelines due: a tampered one can start a build or hold one back, never change what goes
  into an image, and one that can't be read or parses short is an alert, never "no fixes"
  (`integrity.security_index`).
- Resolved versions are restricted to Debian-version characters before they reach a build step
  (`upstream.safe_version`), and a GitHub release's tag and asset digest are checked for shape, and against the
  release notes' own SHA line where there is one (`upstream.parse_github_release`).
- apt, dnf and apk inside build instances check packages with the repositories' keys.
- The Ubuntu CVE scan's OVAL file comes from `security-metadata.canonical.com` over HTTPS only (Canonical publishes no
  signature or checksum for it), into the test instance, which is thrown away. A tampered file can only misreport
  the CVE counts in the manifest, never change the image; one older than 14 days, for another release, or that leaves
  a notice evaluated as error or unknown or missing from oscap's results is recorded as unknown, and so is one where
  no notice says "No subscription required", as when Canonical rewords it
  (`integrity.OVAL_EXTRACT`). `oscap` comes from Ubuntu's archive through the instance's apt. The AlmaLinux scan's
  ALSA OVAL comes from `security.almalinux.org` on the same terms (HTTPS only, the same age and evaluation
  checks; its definition ids carry no release, so the release check rests on the URL, built from the image's own major
  version), `oscap` from AppStream through dnf. The Rocky Linux scan reads no file of its own: the test instance's
  dnf lists the advisories its packages lack from its repositories' `updateinfo`, metadata dnf checks as it does for
  any install; a mirror that serves stale or trimmed metadata can only misreport the counts, and fewer than 100
  advisories known is recorded as unknown (`integrity.parse_updateinfo_scan`). That floor is well under what dnf
  knows (701 security advisory lines in the GenericCloud VM, 248 in the minimal container: the first real builds,
  2026-12-17), so it only catches metadata that wasn't read at all: a 0 from this scanner rests on the mirror, since
  `repomd.xml` is unsigned and dnf checks only the files against it, and a mirror that trims the metadata while staying
  above the floor hides every advisory it drops. The Alpine scan's test instance only
  lists its installed packages; the runner matches them against the image release's secdb from
  `secdb.alpinelinux.org` over HTTPS only (Alpine signs nothing for it), checked to be that release's and
  repository's file: a tampered one can only misreport the counts, and one that can't be read is recorded as unknown
  (`integrity.parse_apk_scan`). Alpine's security indexes are the same secdb files, with each repository's
  `APKINDEX.tar.gz` from `dl-cdn.alpinelinux.org` over HTTPS, read only once its RSA signature verifies, as apk
  checks it, against one of Alpine's x86_64 keys (the `alpine-keys` package's), pinned by sha256 in
  `integrity.APK_KEYS` and shipped in `lib/pvebakery/keys/`: an index with no signature by a pinned key, or whose
  signature doesn't verify, is refused like one that can't be read (`integrity.apkindex_signed`). secdb itself is
  unsigned, so a tampered secdb can still give the wrong fixes.

**Not covered:** pvebakery verifies no signature itself beyond Ubuntu's, AlmaLinux's and Rocky Linux's cloud image
checksum files, Alpine's cloud image and Alpine's `APKINDEX`
(A1 above); Debian's cloud image `SHA512SUMS` rests on HTTPS alone; Canonical's and AlmaLinux's OVAL and Alpine's secdb are only as good as HTTPS
to their hosts; a GitHub release asset is only as good as GitHub's record of
the upload, and checked only if the component that downloads it takes the resolved `sha256` (`check` doesn't require
it); an upstream that is itself compromised and signs or checksums what it serves; a replayed older signed template
index or checksum file (residual risks).

### A2. Controls code inside a build instance

A component, or something it installed, misbehaves. **Mitigation:**

- Build and test instances are tagged and made in the infrastructure's VMID range (`instance.Instance.create`,
  `room.reserve_vmid`), and guest VMIDs can't fall in a build range (`schema.check_all`).
- The image is tested from the exported artefact in a fresh instance, not the one that built it (`pipeline.build`).
- What comes back is data, never run on the node: the package list, `dpkg -S` (`rpm -qa`) and the baseline are parsed
  (`integrity.record_baseline`, `meta_records`); a container's filesystem is exported and a guest's extracted as the
  container's mapped root, with symlinks checked (`instance.Container.export`, `guest.CtGuest.extract`).
- What comes back is bounded: `pct exec` output to 64 MiB (`common.run_capped`), output read back through a file in
  the instance to 64 MiB, in chunks checked against the size and sha256 it reported, all of them within about 30 minutes
  (`instance.Instance.exec_large`),
  a baseline's lists to 512 MiB each decompressed (`integrity.gunzip_capped`); qemu-guest-agent caps a VM's.
- Component files are unpacked under `/tmp` or `/var/tmp` (`naming.component_dir` must be), which the seal empties.
- The image's cron and shadow files written back into a new container go in as its mapped root too, only into real
  directories, never through a symlink (`instance.restore_etc`).

**Not covered:** a component that is malicious by design (it ships in the image); a failed instance kept for
inspection (`terminateOnFailure: false`) runs on until the next build sweeps it; the baseline and the
`config_dir` ownership check are produced by the build instance, so they attest only what it reports; a container
build runs component code in an unprivileged container on the node's own kernel.

### A3. Controls a running guest

**Mitigation:**

- A guest holds only its own secrets (`guest.Guest.push_secrets`, `guest.CtGuest.push_identity`), written mode 0600
  under `<config_dir>/secrets`.
- Refresh replaces its root from the image (a new root disk or filesystem, or a new VM), so persistence on the root
  doesn't survive a refresh (`launch.refresh`).
- Keys read back from a guest are checked to be exactly one public key of the one type its launch template names
  (`ed25519` unless it says `ecdsa-p384`, `mldsa44-ed25519` or `mldsa87-p384`; `launch.public_key`, `sshkeys`): one
  line, no options, a blob of that type's exact layout and length. So are a warm pool's worker host keys and its
  dispatcher's key (`pool`). Whether a P-384 point is on its curve, or an ML-DSA key a real one, isn't checked: a guest
  that sends a bad one only locks itself out.
- The integrity baseline (of `/usr`, `/etc`, `/boot` and `/opt`) lets an audit you run compare it with its image.

- An AlmaLinux or Rocky Linux VM's guest agent takes every command (its packaged allow-list, which leaves out
  `guest-exec`, is emptied)
  and runs them in a permissive SELinux domain (`virt_qemu_ga_t`; `instance.EL_AGENT`), as a Debian or Ubuntu
  guest's agent runs as unconfined root: whoever can call a VM's agent on Proxmox is root in it either way. The rest
  of the guest stays enforcing. The maintainer chose this over EL's own boolean, `virt_qemu_ga_run_unconfined`, which
  lets the agent run unconfined only the programs in its `fsfreeze-hook.d` directories (upstream selinux-policy's
  `virt_supplementary.te`), so a guest-exec of a shell would stay confined and a build's steps would fail.
  A recipe whose guests nothing drives through the agent can set `agentPermissive: false`: its image's agent is the
  package's again, allow-list and confined domain (`instance.AGENT_CONFINED`; [tree](tree.md)).

**Not covered:** persistence on a data volume, which outlives the root by design; a same-identity put-back restores
the old root, compromised or not; files outside the baseline's paths (`/root`, `/home`, `/var`); a container guest
shares the node's kernel.

### A4. Controls a notification endpoint or the command backend

Can read event text, or drop it. **Mitigation:** pvebakery puts no secret value in an event (a secret's write failure
drops the exception text: `instance.write_file`), and the journal has every event, whatever the backend
(`common.slack` prints each one). **Not covered:** an event carries the tail of a failing command's output, from tree
code or a guest, or an error's message about one of pvebakery's own state or cache files, which hold no secret value:
tree code must not print secrets, and a compromised guest can put misleading text into an alert (mentions and links
are stripped: `common.slack`).

### A5. Out of scope

Root on any node; write access to the tree or the site config; the Proxmox VE host software itself; physical access.

## Mitigations at a glance

| Threat | Mitigation | Code |
|---|---|---|
| A tampered parent | The upstream's checksum (Debian's sha512 over HTTPS; Ubuntu's, AlmaLinux's and Rocky Linux's sha256 over HTTPS, their signature checked with sqv against the pinned key; Alpine's sha512 over HTTPS, the image fetched and its own signature checked with sqv against the pinned key before any node downloads it; Proxmox's signed index), checked at download and at every build | `upstream.resolve_parent`, `upstream.verify_signed`, `upstream.verify_signed_image`, `lib/pvebakery/keys/`, `parents.cache_parent`, `pipeline.build` |
| A file in the storage that pvebakery didn't publish | Before any import, its sha512 must be its published manifest's; a pin with no manifest is refused; a refusal holds (a file that can't be read now is retried instead) | `distribution.verify_image`, `launch.check_image` |
| A bad image reaching guests | Test phases and health checks in a fresh instance from the exported artefact; publish only on pass. The CVE scan is recorded, never blocking | `pipeline.build`, `integrity.cve_scan` |
| A refresh that breaks a guest | Health check after refresh; same-identity puts the old root back; two-slots keeps the old slot; failures are held, not retried in a loop. A container's cores, memory, swap and CPU weight, which the scheduled run sets while it runs, are checked and put back the same way; a new limit is compared with what the container uses first | `guest.Guest.healthy`, `recovery`, `launch.set_hold`, `resize` |
| A secret that can't be read breaking a guest | Every secret, from a file or a source, is read before the guest is changed, with no fallback value; one that can't be read fails the launch or refresh with nothing touched, naming the secret, its file or source and ref, and the error's type, never the error's text, a command's output or the value | `secretsrc.read_secrets`, `launch.refresh` |
| A weak secret guessed from a pasted `guests.json` | Its fingerprints are HMAC-SHA256 with a 32-byte key kept beside the source credentials, never a plain hash; a fingerprint and the key never go into a log, notification, metrics line or error, and `secrets status` prints only a state (current, changed, removed or unknown). A backup of the whole cluster filesystem holds the key too | `secretprints` |
| A rotated secret breaking a guest | A scheduled rotation is a swap with the usual checks: two-slots (`auto` by default) keeps the old slot running if the new one fails; same-identity guests, and two-slots ones with a `dataVolume`, only warn by default (`notify`), since their swap stops the guest. A rotation that fails isn't tried again with the same values; a ⚠️ a day says so | `secretprints.rotation_check`, `launch.refresh_one` |
| A secret source's command hanging or flooding the runner | A fixed environment, a timeout, a new session whose whole process group is killed, at most 60 KiB of output; a source that times out or exits 75 isn't run again in that run | `secretsrc` |
| A refresh interrupted half-way | A same-identity swap writes a marker before the stop; the next run puts the old root back first. Two-slots is reconciled from what runs, or with neither slot running from the recorded active one | `launch.refresh`, `recovery.resume_swap` |
| Secrets in an image | Secrets go into guests at launch, never at build; test secrets only into the test instance's tmpfs, which is always destroyed; the seal clears machine ID, host keys, `/tmp` and the build's logs under `/var/log` | `instance.SEAL`, `instance.SEAL_LXC` (the deb profile's seals; the rpm and apk profiles' `SEAL_DNF`, `SEAL_LXC_DNF`, `SEAL_APK` and `SEAL_LXC_APK`, `integrity.FAMILIES`), run by `pipeline.build` |
| Destroying something pvebakery doesn't own | Only instances with the build tag in a build range whose owner, a line in their notes, is this build or one that is over (or that has none, while no job of a pvebakery older than the owners may run), read again right before the destroy (one whose owner runs, can't be asked or can't be read is left); and guests with the guest tag and their template's `lt-<name>`, and only while every volume named for the guest is one its config or a snapshot names (Proxmox deletes them all with it; a storage that isn't active then can't be looked at, which is only logged); storage deletes only match pvebakery's own names | `owner.why_kept`, `cleanup.sweep_instances`, `instance.check_ours`, `guest.Guest.ours`, `guest.Guest.only_its_own`, `distribution.remove_file` |
| `init` writing over a site's own config or tree | It creates the site config only where none is (exclusive create, at `/etc/pve/pvebakery/pvebakery.yaml` only), refuses where the cluster has pvebakery state already, and beside this node's older per-node config unless told, and copies an example tree only into a missing or empty directory, staged beside it and renamed into place after the config is written; it writes nothing else, and only the release's own examples | `siteinit.init_site` |
| Two runs at once | One runner by rule (fails closed when unsure, and alerts); at most `jobs.max_builds` builds (1 by default), one per recipe, each with its own staging, VMID and room; and one job at a time that changes images or guests: file locks on the node, and a cluster-wide run record checked and written in one step | `jobs.is_runner`, `jobs.JobLock`, `jobs.mark_job`, `room`, `cluster.mutex` |
| A malformed tree | `check` refuses unknown keys and broken references; every command runs it first | `schema.check_all` |
| A secret-source credential leaking while it's set up | `set-credential` takes it from a prompt that doesn't echo or from stdin (never argv, so never in `ps` or shell history), writes it 0600 beside the old one and renames it over, only under `/etc/pve/priv/pvebakery/sources/`, and prints only the path; `check` reports a credential file as readable, missing or empty, a CLI's version line and a test read's result as `secret-source test` does, never a value | `sourcesetup.set_credential`, `sourcesetup.check` |
| A tampered op package | `install.sh --with-op` refuses 1Password's signing key unless its fingerprint is the pinned one (checked by `pgpkey.py` before apt or debsig sees it), downloads over HTTPS only, and gives apt that key alone for that repository (`signed-by`) | `install.sh` (`install_op`), `lib/pvebakery/pgpkey.py` |
| Untrusted output filling the runner's memory | `pct exec` output, output read back in chunks, and baseline decompression are capped | `common.run_capped`, `instance.Instance.exec_large`, `integrity.gunzip_capped` |

## Residual risks

- **The image storage and guest tags are trusted.** `distribute` skips a node that already holds a file of an image's
  name; a planted or damaged copy there is refused at the next refresh that would use it (and held), not repaired.
  Anyone who can set tags on a VM in a build range or a launch template's VMIDs can make pvebakery destroy it: limit
  tag rights with Proxmox's `user-tag-access` and `registered-tags`. A refresh hashes each image once per node, then
  imports it by file name: a file replaced on that node between the check and a later import in the same run, by
  anyone who can write the storage, isn't hashed again.
- **Root on one node is root on all.** Root SSH between nodes is the cluster's, and its host keys are in the cluster
  filesystem, which every node's root can write; any node can write every node's image store and the cluster's
  state and secrets. A preferred build node also supplies the hash its image is copied back with.
  When the run record has a job on another node, that SSH is also used to ask whether the job's process still runs: a
  read of that node's boot ID and `/proc/<pid>/stat`, nothing else. Builds, refreshes, `distribute` and
  `restore-image` ask it, and so do `run --dry-run`, the weekly summary and `purge`. That node's answer is trusted: a
  false one can hold jobs up, or let one start beside its own.
- **SSH keys are Ed25519 unless a launch template says otherwise.** That is the default for a container's host key, a
  key read back and a warm pool's keys, and nothing moves an existing guest off it. Neither it nor `ecdsa-p384` holds
  against a large quantum computer; the ML-DSA hybrids are meant to, but Debian 13's OpenSSH has neither. While a
  container has two host keys, whoever gets either one can pose as it to a client that trusts that key, and an old key
  goes on working for that until the clients drop it ([rotating one](tree.md#rotating-a-containers-host-key)). A warm
  pool worker's sshd still offers its first-boot keys beside the one the pool file lists.
- **No egress control.** Build and test instances, and guests, reach whatever their network allows; pvebakery doesn't
  enforce an allowlist. Put build instances on a network of their own.
- **The CVE scan never blocks.** It records counts in the manifest; a parent with no scanner, a scan that can't run
  and output that doesn't parse are recorded as unknown, never as zero, and shown as "CVEs unknown". There is no
  policy setting.
- **A replayed template index or checksum file.** Each container parent's version and sha512 come from the node's own
  template index, which `pveam update` fetches over plain HTTP and checks Proxmox's signature on; Ubuntu's,
  AlmaLinux's and Rocky Linux's cloud image checksum files, and Alpine's cloud images, are checked against their
  signatures the same way. A
  signature doesn't prove
  an index or checksum file is current: an attacker on that path who replays an older signed one can hold a parent at
  an older signed build (never an unsigned or arbitrary one).
- **Debian's cloud image checksums rest on HTTPS alone.** Debian publishes no signature beside its cloud images'
  `SHA512SUMS`: whoever can serve `cloud.debian.org` with a valid certificate can pick the Debian VM parent.
- **A node cut off from the cluster isn't stopped.** Jobs on different nodes are kept apart by the run record in the
  cluster filesystem, checked and written in one step under a cluster-wide lock (a directory in `/etc/pve/priv/lock`,
  as Proxmox VE's own). A job whose node can't be asked is treated as finished only once its unit limits have passed, and
  one on an offline node doesn't hold up the others at all: that node can't write the cluster's state, but a build it was
  running goes on, on a third node too if it can still reach it over SSH, and the next build on that third node destroys
  its instances. When it's back in the cluster it publishes and records nothing if another build of that pipeline was
  recorded meanwhile. `cache` takes no lock.
- **Hooks get guest-written data as root.** `hooks.export_journal` runs as root on the node against a volume the guest
  wrote: treat that input as hostile in the hook.
- **An archived image comes back only as its manifest records it.** `restore-image` checks the image `hooks.restore`
  wrote against the sha512 in its manifest on the runner (and its baseline against the manifest's sha256), so a
  tampered archive can't put a different image into distribution; the manifests themselves are as trusted as the
  runner's `<storage.base>/lib`. `hooks.archive` hands the archive each image and its manifest, so whoever can read
  the archive can read every image in it, secrets baked in included (none should be: secrets go in at launch).
- **Secrets' modes in guests are what a new file gets.** A secret is written with umask 077 (a new `config_dir`
  above it 0755, a new `secrets` 0700); an existing file or directory in the image keeps its mode, so an image that
  ships `<config_dir>/secrets` with loose modes loosens them. Every step and launch-template command pvebakery runs
  in a VM (build and test steps, `launchCommand`, `healthCheck`, `handoverCheck`, `idleCheck`) runs under umask 022,
  as in a container, whatever the guest agent's own (Rocky Linux 10's, and likely AlmaLinux 10's, is 077): a file
  such a command makes without its own `chmod` or `umask`, a config rendered from a secret say, is readable by every
  local user.
- **A secret source's token outlives the cluster.** Root on any node can already read every guest's secrets, so a
  token scoped to them adds no reader on the cluster; but a stolen token keeps working elsewhere, and gets each new
  value after a rotation. Use a dedicated vault, a read-only account that sees only it, the manager's network
  restrictions where it has them, and rotate the token itself. Providers without a machine identity (a CLI that logs
  in as a user, with a master password) are out of scope.
- **A tree author can name any ref a source's token reaches** and have it written into a guest they define. They can
  do the same today with any file in `secrets.dir`, so this adds no capability: the token's scope bounds it. A
  source's `env` checks are a guard against mistakes, not a boundary: the config is trusted as code.
- **A secret source is a dependency of every launch and refresh that uses it,** never of a guest that's already
  running: an outage fails those before any change, and they are retried each run. A pipeline whose `testSecrets`
  use it waits too: its build stops before any instance is made and backs off for 6 hours. The scheduled run's
  rotation check reads each guest's sources once a day (unless `secretRotation: manual`), so a manager's audit log
  shows those reads daily.
- **A rotation doesn't revoke the old value.** Old values stay in a two-slots guest's stopped rollback slot and a
  same-identity guest's parked root until the next refresh deletes them, and a rollback brings them back. Revoke an
  old value in the manager only once `secrets status` shows every guest on the new one.
- **A data volume, by design, survives refresh**, and so does anything planted on it.
- **The baseline's skips.** It skips `guest.config_dir/*` and `<config_dir>/secrets/*` (a launch writes there; the
  `config_dir` entry itself isn't skipped: every build makes it 0755 and root's, so an audit sees a `chmod` or `chown`
  of it), and
  for a container its network file (`/etc/network/interfaces` on Debian, systemd-networkd's
  `/etc/systemd/network/eth0.network` on Ubuntu) and `/etc/resolv.conf`, which Proxmox writes at each start; and for
  a container image that keeps ssl-cert, the snakeoil certificate and key each guest's first boot makes or replaces,
  with their hash link in `/etc/ssl/certs` (skipped by its target). OpenSSL trusts a certificate in that directory
  through its hash link, so root in a guest could put a CA of its own in the snakeoil certificate's place unseen by an
  audit. That is root already; an image that doesn't need ssl-cert has it purged, and none of this is skipped.
  **Accepted by design:** without the skip, that link was reported as drift in every such guest, so an audit
  couldn't tell a planted CA from the normal case anyway; the skip trades a signal that was only noise for audits that
  are clean. An Alpine VM's baseline also skips cloud-init's `/etc/udev/rules.d/70-persistent-net.rules`, one rule
  pinning `eth0` to the guest's own MAC, so it differs in every guest. It's skipped by path, not checked by content,
  so a rule root adds there (a udev rule can `RUN+=` a program) goes unaudited; that is root already, and the same
  trade. `/etc/inittab` isn't skipped: Alpine rewrites its serial getty line at every boot, so an audit reports it in
  every guest, and any other change to it is tampering an auditor can see. An AlmaLinux or Rocky Linux VM's baseline
  also leaves out rpm's SQLite shared-memory file, `/usr/lib/sysimage/rpm/rpmdb.sqlite-shm` (its exact path only, a
  `# skip-shm:` rule, format v4; measured on Rocky Linux; an AlmaLinux guest's audit passed). It's passed only while
  it's a regular file with exactly its database's recorded mode, owner and group and no execute, setuid, setgid or
  sticky bit, and its bytes are exactly a WAL index SQLite makes over an empty WAL (`integrity.wal_index_empty`):
  fixed but for four read marks, each one of two values, and one 4-byte salt that SQLite makes random, so root can keep
  only those few bytes there, can't make the index point at frames, and it can't be executable or a symlink. What it
  still can't see: an audit reads a snapshot, so bytes root puts there and puts back between two audits go unseen, as
  for any audited file; the four read marks carry four bits and the salt 32, since any value there passes; and the exact
  bytes come from SQLite's format, its own `-shm` and an AlmaLinux 10 guest, after a read-only open and a read-write one
  that changed nothing, so a guest whose SQLite writes the index otherwise reports the file (noise, never a pass). An
  audit written to v4's rule as v0.7.0 to v0.9.0 published it (no content check, same format number) still passes any
  bytes there until it's updated ([design](design.md)). A file of that name elsewhere, the database and its WAL stay
  audited. Without the rule, every such guest reported the file, noise that hid nothing an auditor could act on.
  `config_dir` must be `/etc/<name>`, not one of the system's own directories (`config.NEVER_SKIP`), and a build fails
  if a package in the image owns it or anything under it (`dpkg -S`; it fails closed if it can't tell). A directory
  no package owns but that root's own hooks or services read is still the site's responsibility: files planted there
  go unaudited, and so do files a component (not a package) puts there.
- **A recipe's `baselineSkip`** leaves more files out, but only under `guest.config_dir`, and never in a directory
  named like code (`bin`, `sbin`, `lib`, `libexec` and the like): a pattern can't name one, and no skip matches a path
  in one even when a wildcard directory (`app/*/*`) would. Only directory names are checked, so a file pattern such
  as `hooks/*.sh` is allowed. Whatever root's own hooks or services read from a skipped file goes
  unaudited, and the recipe's author decides what's safe to skip.
