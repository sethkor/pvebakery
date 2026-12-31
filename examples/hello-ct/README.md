# hello-ct (container)

The `hello` example as an unprivileged container: the same page and unit, the component's phases run through
`pct exec` instead of the guest agent, and an image exported as a root filesystem archive (`.tar.zst`). A complete
tree of its own.

OS: Debian 13 (the Proxmox VE standard template), and Ubuntu 24.04, Ubuntu 26.04, AlmaLinux 10, Rocky Linux 10 and Alpine 3.24
(their Proxmox VE templates), each off until you set `enabled: true` in its pipeline.

| File | What |
|---|---|
| `components/hello-ct/1.0.0.yml` | The page and unit, as in `hello` (with `python3-minimal` installed first: Debian's container template has no Python), plus a test that the pipeline's test secret arrived root-only, mode 0600 |
| `components/hello-ct/1.1.0.yml` | The same, installing Python with `apt-get` where there is one and with `dnf` otherwise, so it runs on AlmaLinux and Rocky Linux too. The Debian and Ubuntu recipes stay on 1.0.0: a version is never edited, and 1.1.0 does the same there |
| `components/hello-ct/1.2.0.yml` | The same, also installing Python with `apk` where there's neither, and the service as an OpenRC init script (run as `nobody`) where there's no systemd, so it runs on Alpine too. The other recipes stay where they were: a version is never edited |
| `recipes/hello-ct/1.0.0.yml` | The Debian 13 recipe (its name doesn't say so; only the others need telling apart): `kind: lxc`, parent the Proxmox VE Debian 13 standard template |
| `recipes/hello-ct-ubuntu/1.0.0.yml` | The same on Ubuntu 24.04 LTS: parent the Proxmox VE Ubuntu 24.04 standard template (it has python3 already, and no snapd to purge) |
| `recipes/hello-ct-ubuntu26/1.0.0.yml` | The same on Ubuntu 26.04 LTS: parent the Proxmox VE Ubuntu 26.04 standard template (python3 too, no snapd) |
| `recipes/hello-ct-almalinux/1.0.0.yml` | The same on AlmaLinux 10: parent Proxmox VE's AlmaLinux 10 template, the component's 1.1.0 |
| `recipes/hello-ct-rocky/1.0.0.yml` | The same on Rocky Linux 10: parent Proxmox VE's Rocky Linux 10 template, the component's 1.1.0 |
| `recipes/hello-ct-alpine/1.0.0.yml` | The same on Alpine 3.24: parent Proxmox VE's Alpine 3.24 template (Proxmox has no 3.25 one yet), the component's 1.2.0 |
| `infrastructure/default.yml` | As in `hello` |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/hello-ct.yml` | The recipe, with `testSecrets`: a secret written into the test instance only |
| `pipelines/hello-ct-ubuntu.yml` | The Ubuntu recipe, the same way; disabled until you set `enabled: true`. The Ubuntu template is cached on every node either way, as every recipe's parent is: delete the recipe and pipeline if you don't want it |
| `pipelines/hello-ct-ubuntu26.yml` | The Ubuntu 26.04 recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete the recipe and pipeline if you don't want it |
| `pipelines/hello-ct-almalinux.yml` | The AlmaLinux recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete the recipe, the pipeline and `components/hello-ct/1.1.0.yml` if you don't want it |
| `pipelines/hello-ct-rocky.yml` | The Rocky Linux recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete the recipe and the pipeline if you don't want it, and `components/hello-ct/1.1.0.yml` too once neither the AlmaLinux nor the Rocky Linux recipe uses it |
| `pipelines/hello-ct-alpine.yml` | The Alpine recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete the recipe, the pipeline and `components/hello-ct/1.2.0.yml` if you don't want it |
| `launch-templates/hello-ct.yml` | A `same-identity` container, CT 9011: its root filesystem swapped on refresh; VMID, MAC, host name, SSH host key and data volume kept; one named secret |

The secret: create it before building or launching, in the secrets directory: a root-only file named
`hello-ct-test-secret` under `secrets.dir`:

```sh
install -d -m 0700 /etc/pve/priv/pvebakery/secrets
install -m 0600 /dev/null /etc/pve/priv/pvebakery/secrets/hello-ct-test-secret
printf '%s' 'any test value' > /etc/pve/priv/pvebakery/secrets/hello-ct-test-secret
```

It is written into the test instance at build time under `/run/pvebakery/secrets` (the site config's
`guest.test_secrets_dir`), where the component's test checks it, and into the guest at launch under
`/etc/pvebakery/secrets` (`guest.config_dir`'s `secrets`), where the launch template's health check does; never into
the image. The component's `secretsDir` default and the health check name those paths: a site that sets either
directory changes them with it. The guest's SSH host key (`hostKey`) is made in the secrets directory at the first
launch and written into every root filesystem the container gets, so its clients see the same key after each
refresh. It's an Ed25519 key: [docs/tree.md](../../docs/tree.md#ssh-key-types) has the other types, and how to move a
container to one.

## Minimum requirements

Cells marked measured were measured on a Proxmox VE 9 node on 2026-12-11, the Ubuntu 26.04, Rocky Linux and Alpine columns
on 2026-12-17 (their first real builds); the rest is what the code checks or what this tree sets.

| What | Debian (`hello-ct`) | Ubuntu 24.04 (`hello-ct-ubuntu`) | Ubuntu 26.04 (`hello-ct-ubuntu26`) | AlmaLinux (`hello-ct-almalinux`) | Rocky Linux (`hello-ct-rocky`) | Alpine (`hello-ct-alpine`) |
|---|---|---|---|---|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped; not measured lower | 2048 MiB: build and test passed with a 1024 MiB, 2-core test instance (measured: build 162 s, test 49 s, the CVE scan 31 s), but its `oscap` peaks at about 980 MiB, too close to 1024; `check` warns with less | 2048 MiB, as for 24.04 (the same `oscap` scan); `check` warns with less. Measured: the test container peaked at about 390 MiB (5 s samples, the scan included); build and test 257 s | 2 cores, 2048 MiB as shipped; not measured | 2 cores, 2048 MiB as shipped. Measured (built with https://github.com/sethkor/pvebakery/pull/167's first-boot preset fix, without which the test fails): the test container used 25 MiB at rest; build and test 152 s | 2 cores, 2048 MiB as shipped. Measured (built with https://github.com/sethkor/pvebakery/pull/172's baseline fix, without which the build fails: the template has no `/boot`): the test container used about 15 MiB at most (5 s samples, the scan included); build 67 s, test 24 s, 99 s in all |
| Root disk (`rootDiskGiB`) | 4 GiB | 4 GiB | 4 GiB | 4 GiB | 4 GiB | 4 GiB |
| Image | Not measured | 127,837,254 bytes (`.tar.zst`, measured) | 145,867,068 bytes (`.tar.zst`, measured); 336 MiB used on a launched container | Not measured | 93,413,770 bytes (`.tar.zst`, measured, with https://github.com/sethkor/pvebakery/pull/167); 240 MiB used on the test container | 16,765,153 bytes (`.tar.zst`, measured, with https://github.com/sethkor/pvebakery/pull/172); 35 MiB used on a launched container |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (18 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less | The same (from the code) | The same (from the code) | The same (from the code) | The same (from the code) | The same (from the code) |
| Disk storage (`storage.disk`) | The build and test instances' root filesystems (`rootDiskGiB` each) and the guest's root filesystem and 1 GiB data volume. A storage of its own, separate from pvebakery's | The same, for the instances | The same, for the instances | The same, for the instances | The same, for the instances | The same, for the instances |
| Memory on the runner node | Not measured; the same export as the Ubuntu 24.04 one, so about the same (derived) | About 1 GiB free: `/usr/bin/time -v pvebakery run` peaked at 969,736 kB, GNU time's largest single process among pvebakery and the children it waited for, most likely the `zstd -19 -T0` export, whose memory grows with the node's core count (measured) | About 1 GiB free: 876,612 kB, measured the same way | Not measured | About 1 GiB free: 867,804 kB, measured the same way | About 250 MiB: 245,172 kB, measured the same way (its export is small) |
| Guest (`launch-templates/hello-ct.yml`) | 1 core, 512 MiB, no swap, a 1 GiB data volume; root disk the recipe's 4 GiB | Not launched by this tree | Not launched by this tree | Not launched by this tree | Not launched by this tree | Not launched by this tree |
