# hello (VM)

The smallest useful pipeline for a VM. This directory is a complete tree:
point `tree:` at it, or copy its files into your own.

OS: Debian 13 (the cloud image), and Ubuntu 24.04, Ubuntu 26.04, AlmaLinux 10, Rocky Linux 10 and Alpine 3.25 (their
cloud images), each off until you set `enabled: true` in its pipeline.

| File | What |
|---|---|
| `components/hello/1.0.0.yml` | Writes a page and a small web server unit (`python3 -m http.server`, as a dynamic user) in `build`, checks the unit in `validate`, and fetches the page in `test` |
| `components/hello/1.1.0.yml` | The same, with the service as an OpenRC init script (run as `nobody`) where there's no systemd, so it runs on Alpine too. The other recipes stay on the component's 1.0.0: a version is never edited, and 1.1.0 does the same there |
| `recipes/hello/1.0.0.yml` | The Debian 13 recipe (its name doesn't say so; only the others need telling apart): `kind: vm`, parent the Debian 13 cloud image, the `hello` component, a 4 GiB root disk |
| `recipes/hello-ubuntu/1.0.1.yml` | The same on Ubuntu 24.04 LTS: parent the Ubuntu cloud image, whose seal purges snapd, an 8 GiB root disk (1.0.0 had 4 GiB: [below](#minimum-requirements)) |
| `recipes/hello-ubuntu26/1.0.1.yml` | The same on Ubuntu 26.04 LTS: parent the Ubuntu 26.04 cloud image, whose seal purges snapd too, an 8 GiB root disk (1.0.0 had 4 GiB: [below](#minimum-requirements)) |
| `recipes/hello-almalinux/1.0.0.yml` | The same on AlmaLinux 10: parent AlmaLinux's GenericCloud image, SELinux enforcing, a 10 GiB root disk (the image's own size, from its qcow2 header on 2026-12-16) |
| `recipes/hello-rocky/1.0.0.yml` | The same on Rocky Linux 10: parent Rocky Linux's GenericCloud Base image, SELinux enforcing, a 10 GiB root disk (the image's own size, from its qcow2 header on 2026-12-17) |
| `recipes/hello-alpine/1.0.0.yml` | The same on Alpine 3.25: parent Alpine's cloud-init image, the component's 1.1.0, a 4 GiB root disk (the image's own disk is about 0.44 GiB, from its qcow2 header on 2026-12-17) |
| `infrastructure/default.yml` | Build node rule `runner`, 2 cores, 2 GiB, VMIDs 9900-9999 for build instances, `vmbr0` untagged |
| `distribution/every-node.yml` | Every node, keep the newest 3 |
| `pipelines/hello.yml` | The recipe above, built daily when a dependency changes, and at least every 30 days |
| `pipelines/hello-ubuntu.yml` | The Ubuntu recipe, scheduled the same way; disabled until you set `enabled: true`. The Ubuntu cloud image is cached on every node either way (every recipe's parent is): delete this file and `recipes/hello-ubuntu/` if you don't want it |
| `pipelines/hello-ubuntu26.yml` | The Ubuntu 26.04 recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete this file and `recipes/hello-ubuntu26/` if you don't want it |
| `pipelines/hello-almalinux.yml` | The AlmaLinux recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete this file and `recipes/hello-almalinux/` if you don't want it |
| `pipelines/hello-rocky.yml` | The Rocky Linux recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete this file and `recipes/hello-rocky/` if you don't want it |
| `pipelines/hello-alpine.yml` | The Alpine recipe, the same way; disabled until you set `enabled: true`, its parent cached on every node either way: delete this file, `recipes/hello-alpine/` and `components/hello/1.1.0.yml` if you don't want it |
| `launch-templates/hello.yml` | A `two-slots` guest: VMs 9001 and 9002 in turn, DHCP, the health check from the image |
| `launch-templates/hello-same.yml` | The same image as a `same-identity` guest: VM 9003 with a fixed documentation MAC and address, a data volume, its root disk swapped on refresh inside a window |

What to try with it: build, launch, then add `components/hello/1.0.1.yml` with a different greeting and a recipe
`1.0.1` that uses it, point the pipeline at `hello/1.0.1`, build again, and watch `pvebakery refresh hello hello-same`
replace the guests: 9001 and 9002 swap slots, and 9003 keeps its VMID, MAC and address. (Naming them refreshes them now;
a bare `pvebakery refresh` leaves `hello-same` until its window, 02:00-05:00.)

The page is served on port 8080 inside the guest; nothing in the tree opens a firewall for it.

## Minimum requirements

Cells marked measured were measured on a Proxmox VE 9 node on 2026-12-11, the Ubuntu 26.04, Rocky Linux and Alpine columns
on 2026-12-17 (their first real builds), unless a cell gives another date; the rest is what the code checks or what this tree sets.

| What | Debian (`hello`) | Ubuntu 24.04 (`hello-ubuntu`) | Ubuntu 26.04 (`hello-ubuntu26`) | AlmaLinux (`hello-almalinux`) | Rocky Linux (`hello-rocky`) | Alpine (`hello-alpine`) |
|---|---|---|---|---|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped; not measured lower | 2048 MiB at least (measured): its CVE scan's `oscap` peaked at 980 MiB RSS (5.8 s) and was killed out of memory in a 1024 MiB VM (the scan is then recorded as failed); `check` refuses less | 2048 MiB as shipped; `check` refuses less. Measured: `oscap` peaked at 359 MiB (its cgroup's peak, 6.4 s), with the guest using about 440 MiB before it, so less would likely do, but `check` keeps the 24.04 floor; build and test 460 s | 2 cores, 2048 MiB as shipped; not measured | 2 cores, 2048 MiB as shipped. Measured: the test instance used about 505 MiB at rest, and its scan's `dnf updateinfo` peaked at 54 MiB; build and test 431 s | 2 cores, 2048 MiB as shipped. Measured: Proxmox VE read the build instance at about 230 MiB used at most and the test instance at about 200 MiB (5 s samples); its scan only lists installed packages in the guest. Build 92 s, test 170 s (most of it the three reset rounds, 27.5 s median to the guest agent), 272 s in all |
| Root disk (`rootDiskGiB`) | 4 GiB, the example's setting | 8 GiB, as for 26.04, whose cloud image is the same size: its build also adds a second kernel when the image's own is behind. 4 GiB was enough for the measured build on 2026-12-11; 4 GiB with a new kernel hasn't been tried. On 2026-12-29 this recipe's 1.0.1 installed a newer kernel than the image's and passed with 8 GiB: 1.5 GiB used on the finished image's root filesystem plus 64 MiB on its separate `/boot`, with only the new kernel kept (measured; the build's peak was not) | 8 GiB. The cloud image's own disk is 3.5 GiB, as 24.04's (its qcow2 header, checked 2026-12-17). 4 GiB was enough on 2026-12-17 (2.1 GiB used on a launched guest's root filesystem, measured), but on 2026-12-29, with a newer kernel out than the image's, a build of another recipe with this parent ran out of space at `apt full-upgrade` with 4 GiB and passed with 8 GiB. The same day this recipe's 1.0.1 installed the newer kernel and passed with 8 GiB: 1.8 GiB used on the finished image's root filesystem plus 82 MiB on its separate `/boot`, with only the new kernel kept (measured; the build's peak was not) | 10 GiB, the GenericCloud image's own disk size (a build never shrinks it) | 10 GiB, the GenericCloud Base image's own disk size (checked 2026-12-17); 1.1 GiB used on a launched guest (measured) | 4 GiB, the example's setting: growpart filled it (3.7 GiB root filesystem), with 137 MiB used on a launched guest; the image is a 189,792,256-byte qcow2 (measured) |
| Test instance's `/tmp` | - | Room for the 55,489,635-byte OVAL file (measured, uncompressed) and `oscap`'s results file | Room for resolute's OVAL file, 21,252,093 bytes uncompressed (checked 2026-12-17), and `oscap`'s results file | Room for AlmaLinux's OVAL, about 16 MB uncompressed (checked 2026-12-16), and `oscap`'s results file | - (its scan, `dnf updateinfo`, downloads only dnf's own metadata) | - (its scan only lists installed packages; the runner reads secdb) |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (18 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less | The same, with its 8 GiB `rootDiskGiB` (26 GiB on the build node) | The same as Ubuntu 24.04's | The same, with its 10 GiB `rootDiskGiB` (30 GiB on the build node) | The same as AlmaLinux's | The same as Debian's (18 GiB on the build node) |
| Disk storage (`storage.disk`) | The build and test instances' disks (`rootDiskGiB` each) and each guest's root and data disks (`hello`: 4 GiB a slot; `hello-same`: 4 GiB plus its 1 GiB data volume). A storage of its own, separate from pvebakery's | The same, for the instances (8 GiB each) | The same, for the instances (8 GiB each) | The same, for the instances | The same, for the instances | The same, for the instances |
| Memory on the runner node | Not measured; a VM run of the Ubuntu 24.04 recipe is the guide (derived) | About 200 MiB: `/usr/bin/time -v pvebakery run` peaked at 199,368 kB, GNU time's largest single process among pvebakery and the children it waited for (measured) | About 200 MiB: 193,448 kB, measured the same way | Not measured | About 200 MiB: 193,540 kB, measured the same way | About 200 MiB: 193,420 kB, measured the same way |
| Guests (launch templates) | `hello`: 1 core, 1024 MiB; `hello-same`: the same plus a 1 GiB data volume. Root disk: the recipe's 4 GiB | Not launched by this tree | Not launched by this tree | Not launched by this tree | Not launched by this tree | Not launched by this tree |
