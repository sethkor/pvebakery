# github-actions-runner

A self-hosted GitHub Actions runner image, built and kept current by pvebakery, in the two shapes runners usually take.
A complete tree of its own.

OS: Debian 13 (the cloud image); not built on Ubuntu.

| File | What |
|---|---|
| `components/github-actions-runner/1.0.0.yml` | Installs the runner from `actions/runner`'s release (version and sha256 from the recipe, checked before unpacking), a `runner` user, and `runner-register`; no registration (that needs a token, which images never hold) |
| `recipes/github-actions-runner/1.0.0.yml` | `kind: vm`, the runner component, its version and checksum resolved from the `github-runner` source, and the build tools your jobs need |
| `infrastructure/default.yml` | As in `hello`. Its build instances also reach `github.com` and `release-assets.githubusercontent.com` (the runner's release), and pvebakery's runner node reaches `api.github.com` to resolve it: allow them in your firewall |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/github-actions-runner.yml` | Rebuilt when a new runner release, a new parent or a Debian security fix appears |
| `launch-templates/runner-ephemeral.yml` | Strategy `template`: a template VM per node (9021-9024, two VMIDs a node used in turn), for a runner manager to make linked clones from, one per job |
| `launch-templates/runner-persistent.yml` | Strategy `same-identity` with a `githubRunner` block: VM 9031, registered after each launch and refresh, and its status polled before the old root disk is deleted |

The `github-runner` source is defined in the site config (`sources:` in [pvebakery.yaml](../pvebakery.yaml)); a recipe's
`{resolve: github-runner}` is its latest release's version, `{resolve: github-runner, field: sha256}` the checksum
GitHub publishes for the `linux-x64` tarball.

Registration: the token comes from a helper you install on pvebakery's runner node (the node that runs refreshes, not
the GitHub runner), `/usr/local/lib/<app>/github-app.sh`
(`githubRunner.app` names `<app>`), which holds a GitHub App's key there and prints a short-lived registration token
for `github-app.sh registration-token` and the runner's state (`online busy=false`, `offline …` or `absent`) for
`github-app.sh status`; never from the image or the tree. pvebakery runs `register` in the guest as root with the token on
its stdin: here `runner-register https://github.com/example-org self-hosted`, which runs `config.sh` as the `runner`
user and installs the service. Replace `example-org` with your organisation (or an `owner/repo` URL) and the labels
with yours. `github-app.sh status` is called with no argument naming the runner, so each `githubRunner.app` serves one
persistent runner.

Why a runner is a good fit: runners run untrusted code, so rebuilding them from a known image (and, for ephemeral
ones, throwing each away after one job) is exactly the "rebuild, don't patch" model.

## Minimum requirements

Not measured for this tree; what the code checks and what the tree sets (Debian 13 cloud image parent):

| What | Size |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 8 GiB, for the runner and the build tools |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (26 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node: `run` refuses to start a build with less |
| Disk storage (`storage.disk`) | The build and test instances' disks (8 GiB each) and each guest's root disk (`runner-ephemeral`'s template VMs 32 GiB, `runner-persistent` 64 GiB). A storage of its own, separate from pvebakery's |
| Memory on the runner node | About 200 MiB: a VM run of [hello](../hello/README.md#minimum-requirements)'s Ubuntu recipe peaked at 199,368 kB (GNU time's largest single process, measured 2026-12-11) |
| Guests | `runner-ephemeral`: 4 cores, 4096 MiB, a 32 GiB root disk per clone; `runner-persistent`: 4 cores, 8192 MiB, 64 GiB |
