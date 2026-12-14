# Security policy

pvebakery runs as root on Proxmox VE nodes and builds the images your guests boot from, so security reports are
welcome and taken seriously.

## Reporting a vulnerability

**Report privately**, through GitHub's private vulnerability reporting:
[Report a vulnerability](https://github.com/sethkor/pvebakery/security/advisories/new) (the repo's **Security** tab,
**Report a vulnerability**). Please don't open a public issue, discussion or pull request for one.

Include what you can: the version, the Proxmox VE and Debian versions, the steps to reproduce, and what an attacker
gains (for example: code of their choosing in a published image, a parent image or dependency accepted without its
checksum or signature, a secret from the secrets directory written into an image rather than only into a guest, a
command run on a node from a component, recipe or launch template field that should be data, a guest destroyed or
refreshed that pvebakery doesn't own). Leave out real addresses, keys and tokens; a documentation address
(`192.0.2.x`) is fine.

## What to expect

- **Supported:** the latest release only. Fixes go into a new release; older ones aren't patched.
- **Best effort, no SLA.** pvebakery is maintained in spare time. You'll get an acknowledgement when the report is
  read, and the advisory is published with the fixed release, crediting you unless you'd rather not be named.
- **Sponsoring buys no priority.** Every report is handled the same way.

## Scope

In scope: the pvebakery code, its installer and units, the examples under `examples/`, the release tarballs and the
workflows that build them. The [threat model](docs/threat-model.md) says what pvebakery defends against; a way around
one of its claims is a vulnerability. Why pvebakery runs as root at all: the
[README](README.md#why-it-runs-as-root).

Out of scope: Proxmox VE, Debian and the upstream projects a recipe installs (report those to them), what your own
components do (they run as root in the build instance by design), and anyone who can already write the tree or the
site config (they decide what is built; see the threat model).
