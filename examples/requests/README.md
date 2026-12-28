# Requests in plain words

What to ask an AI tool that has the [skill](../../skills/pvebakery/SKILL.md) for, and what it should write. Each
directory is a whole tree that passes `pvebakery check`. Use the request as it is, or copy the nearest tree by hand.

The trees use the examples' stand-in names: nodes `node1` and `node2`, VMIDs from 9001, addresses from `192.0.2.0/24`.
In a real tree they come from your site config, your existing tree, and the plan you say yes to.

What's been tried: an agent with only the skill was given the first request, and its tree was built and launched on a
throwaway Proxmox VE node, which fetched the page (2026-12-29). The trees here pass `check` but haven't been built.

| Request | Tree |
|---|---|
| "Build me an Ubuntu VM with Apache installed, serving a hello world page." | [minimal](minimal/) |
| "Build me an Ubuntu 26.04 VM with 4 cores, 8 GB of memory and a 40 GB disk on node2, VLAN 20, running Apache." | [sized](sized/) |
| "Build me an Apache container at a static address, updated only between 2 and 4 am." | [static-address](static-address/) |
| "Build me an Apache VM that keeps /srv/www on a 20 GB data volume, is highly available and is rebuilt weekly." | [data-ha](data-ha/) |
| "Give it 8 GB and add PHP." (after the first) | [change](change/) |
| "Build me an Apache VM with two slots and a static address." | None: [they conflict](#two-slots-and-a-static-address) |

## What each one shows

- **minimal**: everything not said is a default. "Ubuntu" is the newest one pvebakery has, a VM is `two-slots`, and its
  size is 1 core, 1 GiB and the recipe's 8 GiB disk.
- **sized**: the size, node and VLAN are the launch template's. So is the 40 GiB disk (`rootDiskGiB`): in the recipe it
  would make every build need 90 GiB free. The build still runs where `infrastructure/default.yml` says.
- **static-address**: a container is always `same-identity`, so it can have a fixed address. The request doesn't say
  which address, so the tool asks for it and the gateway. `refreshWindow` is in the site config's timezone.
- **data-ha**: the volume starts empty and hides what the image has in `/srv/www`, so a second component,
  `www-volume`, points Apache there and copies the page in at the first launch only. `ha` needs `replicate`, which
  needs a cluster with ZFS storage on each node. Weekly is the pipeline's `maxAgeDays: 7`; a security fix still
  rebuilds it sooner.
- **change**: `memoryMiB` is an edit to the launch template. PHP is software, so it's a new component version and a new
  recipe version, both 1.1.0, with the pipeline pointed at them. The 1.0.0 files are the same as in `minimal`. A
  `php` component of its own, beside `apache` 1.0.0 in the new recipe version, would be as good.

## Two slots and a static address

`two-slots` runs the old and new guests side by side during a refresh, so they can't share an address, and `check`
refuses it. The tool should say so before it writes a tree, and offer:

- `same-identity` with the static address: one guest that keeps its address, and is down for about a minute at each
  refresh. A `refreshWindow` says when.
- `two-slots` with `address: dhcp`: no downtime, but the address changes at each refresh, so reach it by name. With two
  fixed MACs (`network.macs`) and a DHCP reservation for each, it's always one of two known addresses.
