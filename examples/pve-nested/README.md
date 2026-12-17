# pve-nested (VM)

A throwaway Proxmox VE node in a VM: Proxmox VE (no-subscription) installed on Debian 13's cloud image the way
Proxmox's wiki describes ("Install Proxmox VE on Debian 13 Trixie"), with the changes a cloud image and a fresh node
per guest need. Use it to try an installer, a Proxmox VE feature or an upgrade on a fresh node, away from your real
cluster; a refresh puts a clean one back, and it's off between uses (on demand). It's a single node of its own, not a member of your cluster. Nested guests
go on an internal bridge in it, with DHCP, DNS and NAT out through the VM's own address. A complete tree of its own.

OS: Debian 13 (the genericcloud image); not built on Ubuntu or AlmaLinux.

| File | What |
|---|---|
| `components/pve-nested/1.0.1.yml` | Adds Proxmox's no-subscription repository (its keyring checked by sha256 first), installs the Proxmox kernel, reboots into it, installs `proxmox-ve`, removes the Debian kernel, and sets up the networking and the fresh identity below. Its validate and test phases check the result: the packages, the network files, no node keys in the image, then on a fresh instance Proxmox VE running as a node of its own, `vmbr0` with its NAT rule and dnsmasq answering. The test phase logs whether nested virtualization is available, without failing on it |
| `recipes/pve-nested/1.0.1.yml` | `kind: vm`, parent `debian-13-genericcloud`, the Proxmox keyring's SHA-256 from the wiki, a 16 GiB root disk |
| `infrastructure/pve-nested.yml` | As `default.yml` in the other examples, with 4 GiB for the build and test instances, which run Proxmox VE. Its build instances need `deb.debian.org`, `security.debian.org`, `enterprise.proxmox.com` (the keyring) and `download.proxmox.com` (the repository) |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/pve-nested.yml` | Built when added, when its recipe changes and at least every 30 days, not on every Debian security fix. A new image doesn't touch the test node: its next refresh by name takes it |
| `launch-templates/pve-nested.yml` | A `same-identity` VM, 9081, 2 cores, 4 GiB, a 32 GiB root disk; DHCP only (the image ignores a static `address:`, below); root by your SSH key from a secret; `onDemand` (off between uses). Disabled until you've written the key |

Beside the component, in `components/pve-nested/1.0.1/`, the files it installs, each with a comment saying why.

## What the component does differently from the wiki, and why

Each of these was found the hard way; the comments in the component and its files say the same where the code does it.

- **The Proxmox kernel is installed without Recommends, and grub-pc is pinned out.** The kernel recommends a grub
  platform package (`grub-pc | grub-efi-amd64 | …`). Debian's cloud image already boots with `grub-cloud-amd64`;
  with Recommends, apt adds `grub-pc` beside it, whose install asks which disks to install to, and with nobody to
  answer it fails, and the kernel's install with it. An apt preferences file pins every alternative out, in the
  build and in the guest, so a later `apt-get full-upgrade` can't pull one in either.
- **`/etc/hosts` maps the hostname to the DHCP address, at every boot, before `pve-cluster` starts.** Proxmox VE
  refuses a node name that resolves to a loopback address. The wiki puts the hostname on a fixed address; here the
  address comes from DHCP and the hostname from cloud-init, so `pve-nested-hosts.service` writes the line after
  both and before `pve-cluster`.
- **The VM's own network is systemd-networkd's, matched by `Driver=virtio_net`, with cloud-init's network config
  off.** Not a match on `eth0`: on the cloud image that name came from netplan's `set-name` (cloud-init's network
  config renames the NIC). With cloud-init's network off, the NIC keeps its predictable name (`ens18` or similar),
  and a match on `eth0` leaves the guest with no IPv4 address. The driver matches the VM's NIC whatever its name,
  and none of the nested guests' links. The NIC's MAC is the DHCP client id, so the address stays the same across
  refreshes, though each refresh gives the guest a new machine-id. So the guest takes DHCP only: a static `address:`
  in the launch template (as `hello-same.yml` has) would be silently ignored; use a DHCP reservation instead.
- **`/etc/network/interfaces` is written whole**: loopback and a `source` line for `interfaces.d`, where `vmbr0`
  lives. Installing `proxmox-ve` rewrites the file into `interfaces.new` without that line, which would replace it
  at the next boot. The uplink isn't in it, so the web UI's network Apply never touches the VM's own address.
- **`/run/network` is made before `ifup vmbr0`.** ifupdown2 takes a lock in that directory; on the cloud image it
  doesn't exist until `networking.service` first runs, and a missing directory reads as "Another instance of this
  program is already running" (exit 89).
- **A fresh Proxmox VE identity per guest.** Installing `proxmox-ve` made the build instance a node, with its own
  cluster database (its CA, node keys and name) and root SSH key. The last build step deletes them, so each guest's
  first boot makes its own for its own name. pvebakery's seal does the rest for every image: machine-id, SSH host
  keys and cloud-init's state. `pve-nested-storage.service` then writes the empty database's `storage.cfg`:
  `nested`, a directory storage for the nested guests' disks (there's no LVM thin pool on this install); Proxmox VE
  adds its own default directory storage for templates and ISOs.
- **dnsmasq reads its upstream servers from `/etc/resolv.conf`.** Debian's dnsmasq otherwise takes the cloud
  image's systemd-resolved for the resolvconf package and waits for a file nothing writes, so the nested guests
  would get no DNS.
- **Postfix's `main.cf` names no host.** Installing postfix writes the build instance's name into `main.cf` and
  `/etc/mailname`, so every guest's mail (root's, Proxmox VE's notifications) would carry it. Instead `myhostname` is
  left to postfix's default, the running guest's hostname, and `myorigin` and `mydestination` follow it; nothing is
  rewritten at boot, which the integrity audit would report as drift.
- **`pvebanner.service` is masked**: it rewrites `/etc/issue` at every boot, which the integrity audit would report
  as drift.

## Before you launch it

1. **Your SSH key.** Root logs in by key only (Debian's `PermitRootLogin prohibit-password`), from the secret
   `pve-nested-root-keys`: one public key per line, as in an `authorized_keys` file. Write it into the secrets
   directory on the runner node:

   ```sh
   install -d -m 0700 /etc/pve/priv/pvebakery/secrets
   install -m 0600 ~/.ssh/id_ed25519.pub /etc/pve/priv/pvebakery/secrets/pve-nested-root-keys
   ```

   (your own public key, copied to the node first). To limit where it can be used from, put `from="<your
   network>"` in front of the key, as in any `authorized_keys` file. pvebakery writes it into the guest at every
   launch and refresh, as `/etc/pvebakery/secrets/pve-nested-root-keys`, which the image's sshd reads beside root's
   own `authorized_keys`. Then set `enabled: true` in the launch template.

   That path is `<guest.config_dir>/secrets` with the default `config_dir`. If your site config sets
   `guest.config_dir`, change the path in `components/pve-nested/1.0.1/90-pve-nested-root-keys.conf` (as a new
   component and recipe version) and in the launch template's `healthCheck.command`: otherwise sshd never reads your
   key and every launch's health check fails, rolling it back.
2. **The internal subnet.** `vmbr0` inside the guest uses `198.51.100.0/24`, a documentation range, as a
   placeholder. It works as it is (it's only ever seen inside the VM, behind NAT), but pick a private /24 your network
   doesn't use: change it in `components/pve-nested/1.0.1/vmbr0`, `pve-nested-vmbr0.conf` and the component's
   checks, as a new component and recipe version.
3. **Nested virtualization.** Nested VMs run fast only when the node lets KVM nest: `cat
   /sys/module/kvm_intel/parameters/nested` (or `kvm_amd`) on the node says `Y` or `1`. pvebakery makes every VM
   with `cpu=host`, so the guest then sees `vmx` or `svm`. Without it, nested VMs need KVM turned off (slow);
   nested containers don't care.

## Using it

Find its address from the node (`qm guest cmd 9081 network-get-interfaces`) or your DHCP server, then:

```sh
ssh root@192.0.2.81                    # the test node (its DHCP address)
ssh -J root@192.0.2.81 root@198.51.100.123   # a nested guest on vmbr0, through the test node
```

A nested guest sees every connection through the test node as coming from the test node's `vmbr0` address
(`198.51.100.1`), so a `from=` limit in a nested guest's `authorized_keys` must allow that address, not your own.

Nested containers and VMs go on `vmbr0` with DHCP (addresses `.100` to `.199`): `--net0 virtio,bridge=vmbr0` for
`qm`, `--net0 name=eth0,bridge=vmbr0,ip=dhcp` for `pct`; their disks go on the `nested` storage. root has no
password, so the web UI (`https://<address>:8006`) needs `passwd` first.

**It's on demand, and a refresh wipes it**: `pvebakery refresh pve-nested` makes it, or swaps it onto a fresh root
disk and starts it, whether it was stopped or running, so every test starts on a clean node (a new image's, once
there is one: at most every 30 days, or when you change the recipe). Everything done in the guest is lost, by design
(it has no data volume).
Shut it down when you're done (`qm shutdown 9081` on its node, or the web UI): it stays off, since the daily run and
new images never start, swap or make it, and it isn't started at boot. While you use it, the integrity audit reports what you install (anything under `/usr`, `/etc`, `/boot` or `/opt`) and a
root password as drift: expected on a test node.

For a test you'll repeat (an installer on every release, say), the automated route is a pipeline of its own: a
recipe with this component followed by one of yours whose test phase runs the test. Its test instance is a fresh
Proxmox VE node every time, the build fails if the test does, and you need never launch a guest from it (give it no
launch template).

## Minimum requirements

Not measured here: what this tree sets.

| What | |
|---|---|
| Build and test instances (`infrastructure/pve-nested.yml`) | 2 cores, 4096 MiB; not measured lower (2048 MiB is tight beside apt while Proxmox VE runs) |
| Root disk (`rootDiskGiB`) | 16 GiB (Proxmox VE itself takes about 4 GiB) |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (42 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less |
| Disk storage (`storage.disk`) | The build and test instances' disks and the guest's 32 GiB root disk |
| Guest (`launch-templates/pve-nested.yml`) | 2 cores, 4096 MiB, a 32 GiB root disk (the recipe's 16 grown, for the nested guests' disks and templates); room for one or two small nested guests |
