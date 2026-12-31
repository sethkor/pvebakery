# claude-remote

A headless VM running Claude Code's [Remote Control](https://code.claude.com/docs/en/remote-control) server, so
claude.ai/code, the Claude apps and Claude Desktop can start and continue sessions on it. pvebakery keeps it current:
a new Claude Code stable release or Debian fix builds a new image, and the guest moves to it at night, only when no
session is in use, with its login and transcripts carried over on a data volume. A complete tree of its own.

OS: Debian 13 (the genericcloud image); not built on Ubuntu.

| File | What |
|---|---|
| `components/claude-code/1.0.0.yml` | Claude Code from Anthropic's signed apt repository (key fingerprint checked), pinned to the version the recipe resolved; the repository removed again, and `DISABLE_UPDATES=1` in `/etc/environment` and the unit, so it never updates itself |
| `components/claude-remote/1.0.0.yml` | User `rc` (home `/data/rc`, on the data volume), the `claude-remote` system unit, its launch, health and idle scripts (`components/claude-remote/1.0.0/`), git, `openssh-client` and tmux; `openssh-server` purged |
| `recipes/claude-remote/1.0.0.yml` | `kind: vm`, Debian 13, Claude Code at `{resolve: claude-code-stable}`, then the server |
| `infrastructure/default.yml` | As in `hello`. Its build instances also reach `downloads.claude.ai`, and pvebakery's runner node reaches it to resolve the version: allow them in your firewall |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/claude-remote.yml` | Rebuilt when Claude Code's stable channel, the Debian parent or a Debian security fix has something new, and at 14 days at the latest |
| `launch-templates/claude-remote.yml` | `two-slots` (VMs 9071 and 9072) with a 20 GiB `dataVolume` at `/data`, an `idleCheck`, HA and replication, a 01:00-05:00 window. Disabled until you've set its name |

## What runs

`claude-remote.service` runs `claude remote-control --name <RC_NAME> --spawn same-dir --debug-file
/data/log/remote-control.log` as `rc`, in `/data/rc/work`, with `Restart=always`. `RC_NAME` comes from the launch
template's file `/etc/pvebakery/claude-remote.env`: one name for every slot, so your devices list one environment
across rebuilds. The unit starts only once `/data` is mounted and someone has logged in; until then it's skipped, not
failed. It connects outwards only (HTTPS to Anthropic), so it needs no inbound rule; the sessions it runs need
whatever outbound access your work does (GitHub for clones, say: [Cloning over SSH](#cloning-over-ssh)). Its clock is
kept right by Debian's own time client over NTP (UDP port 123 out): if your firewall blocks that, add a component that
takes the time from the host instead ([docs/tree.md](../../docs/tree.md#two-things-a-component-should-get-right)).
Don't set `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` or `CLAUDE_CODE_DISABLE_FEATURE_FLAGS`: either turns Remote
Control off.

Everything `rc` writes is on the data volume: `~/.claude` (the login, transcripts, child logs) and `~/.claude.json`
(workspace trust, account details), the clones under `work/`, and the server's debug log under `/data/log` (rotated
weekly, 4 kept). `rc` has a fixed UID and GID (650), so the files stay its own in every image. The root disk is disposable.

There's no sshd. The guest is reached through its agent (`qm guest exec`, the Proxmox API), as root on a node.

## Refreshes

Two slots with a data volume ([docs/tree.md](../../docs/tree.md#a-two-slots-data-volume)): the new image boots in the
free slot from its root disk alone and must pass `healthCheck.baked` (`claude --version`). Then the old slot shuts
down, the volume moves over, and the new slot starts the server and passes `claude-remote-check` (the volume mounted,
and the server running and not restarting once you've logged in). Expect about a minute plus the new slot's boot
without the server; a session that was cut off can be resumed from your device, since its transcript is on the volume.

When Anthropic's API doesn't answer, or `claude auth status` says nobody is logged in or the login has ended (its
JSON says so: an error from the command alone doesn't count, and goes on to the server's check), the check passes
without checking the server, and pvebakery's log says why (`health check passed, and said: …`: the launch
template sets `healthCheck.logPassing`). Both are most likely outside the slot, so the old slot would fail them too,
and failing would cost a put-back at every run until the cause cleared. A slot whose own network is broken still
fails while the API looks down: the check fails unless the slot resolves the API's name and has reached its default
gateway (its neighbour entry). A broken CA bundle in the slot can't be told from an outage and passes. A login that
ended needs you either way ([Log in once](#log-in-once)); `systemctl status claude-remote.service` shows whether the
server runs.

That happens only when `claude-remote-idle` (the `idleCheck`) exits 0, asked before the new slot is made and again once
it's up, before the old slot stops (up to a few minutes before): nothing under `~/.claude/projects` or
`~/.claude/child-logs` written in the last 60 minutes (except `bridge-pointer.json`, which the server itself appears to
go on writing with no session active), and no session with a command running (a process that started over 5 minutes
after its session did; what starts with the session, such as its MCP servers, doesn't count, nor does a command
detached from its session). A session's own process isn't a sign of work: the server creates one as it starts, and
keeps each one after its last message. Remote Control has no documented status interface, so that's what idle means
here. Busy, the refresh waits for the next night's window; after 7 nights a warning says so, and it is never forced.
`pvebakery refresh --force claude-remote` refreshes it now,
cutting off whatever runs.

## Log in once

Remote Control needs a full claude.ai login on a Pro, Max, Ultra, Team or Enterprise plan: an API key,
`ANTHROPIC_AUTH_TOKEN`, an `apiKeyHelper`, or a long-lived `claude setup-token` token (`CLAUDE_CODE_OAUTH_TOKEN`)
won't do ("Remote Control requires a full-scope login token"; [Remote Control
docs](https://code.claude.com/docs/en/remote-control), checked 2026-12-16). Such a login can only be made
interactively, and it refreshes itself, so a stored copy would go stale: **it is never a pipeline secret**. You log in
once, in the guest, and the login stays on the data volume, which every refresh hands to the next slot. Until the
login exists the service's unit is skipped, at boot and at each launch, and nothing starts it once you've logged in:
the last command below does.

As root on the guest's node, with `VMID` the active slot (9071 or 9072):

```sh
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc DISABLE_UPDATES=1 tmux new-session -d -s login -c /data/rc/work 'claude auth login'
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux capture-pane -pJ -t login   # open the URL it shows
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux send-keys -t login 'CODE' Enter
```

`claude remote-control` asks two questions the first time, each a line you answer with `y`: whether to trust its working
directory (`Trust /data/rc/work? [y/N]`) and `Enable Remote Control? (y/n)`. Under systemd it can't ask: it exits
(`Workspace not trusted`, or `Remote Control did not start: "Enable Remote Control?" got no answer`) and the unit
restarts for ever. So answer both once the same way: read the pane, answer the question it shows, read it again, until
it says `Connected`, then stop it and start the service:

```sh
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc DISABLE_UPDATES=1 tmux new-session -d -s trust -c /data/rc/work 'claude remote-control --name NAME --spawn same-dir'
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux capture-pane -pJ -t trust   # which question?
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux send-keys -t trust y Enter         # these two for each
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux capture-pane -pJ -t trust   # Connected?
qm guest exec VMID -- runuser -u rc -- env HOME=/data/rc tmux kill-session -t trust
qm guest exec VMID -- systemctl restart claude-remote.service
```

`claude auth status` (run the same way) says when the login ends; logging in again is the first block, then the
last command above, `systemctl restart claude-remote.service`, so the server starts on the new login at once. A
refresh never touches the login.

Anyone who is root on a node, or can restore the VM's backup, can read the login: treat both as access to the
claude.ai account.

## Cloning over SSH

Only if your sessions clone private repositories, or push. Pin GitHub's RSA host key and use an RSA-4096 key, not
Ed25519 or P-256 (the type of GitHub's ECDSA host key): NIST's [transition
schedule](https://csrc.nist.gov/projects/crypto-transitions), as updated 2026-12-30, deprecates curves smaller than 384
bits, "including P-256 and Ed25519", and disallows them after 31 December 2027. That is newer than the dates in NIST IR
8547 (2030 and 2035). RSA is a stopgap: the same schedule deprecates it after 2028 and plans to disallow it after 2032.
The SSH keys pvebakery itself makes or reads in guests are Ed25519 unless a launch template [names another
type](../../docs/tree.md#ssh-key-types) ([issue 361](https://github.com/sethkor/pvebakery/issues/361)).

Everything here goes in `rc`'s home on the data volume, so
once is enough. As root on the guest's node, with `VMID` the active slot, first the host key (this replaces any
`known_hosts` and `config` already there):

```sh
qm guest exec VMID -- runuser -u rc -- install -d -m 0700 /data/rc/.ssh
qm guest exec VMID -- runuser -u rc -- sh -c 'printf "%s\n" "Host github.com" "  HostKeyAlgorithms rsa-sha2-512,rsa-sha2-256" "  UpdateHostKeys no" > /data/rc/.ssh/config'
qm guest exec VMID -- runuser -u rc -- sh -c 'ssh-keyscan -t rsa github.com > /data/rc/.ssh/known_hosts'
qm guest exec VMID -- runuser -u rc -- ssh-keygen -lf /data/rc/.ssh/known_hosts
```

Without `UpdateHostKeys no`, ssh would add GitHub's other host keys to the file by itself. Go on only if the last
command prints the RSA fingerprint [GitHub
publishes](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints);
if not, delete `/data/rc/.ssh/known_hosts`. Then the sessions' own key:

```sh
qm guest exec VMID -- runuser -u rc -- sh -c 'ssh-keygen -q -t rsa -b 4096 -N "" -C claude-remote -f /data/rc/.ssh/id_rsa'
qm guest exec VMID -- cat /data/rc/.ssh/id_rsa.pub
```

`qm guest exec` prints JSON: the public key is `out-data` without the `\n` at its end. Add it to one repository as a
deploy key, with write access only if sessions push: every session can read the private key, so don't add it to your
account.

## Why a VM, not a container

Remote Control sessions run commands the model writes, and whatever those install or clone: code nobody reviewed. A
container shares its node's kernel, so one kernel escape is root on the node, with the cluster's secrets in
`/etc/pve/priv` and every other guest. A VM puts a hypervisor between the two. The data volume handover also moves a
VM disk between two VMIDs, and the login and checks go through the guest agent.

## Before you enable it

- Set `RC_NAME` in the launch template's `files` (`example` here) to the name you want on your devices.
- Set `vmids`, `node`, `network` and `macs` to yours, and `refreshWindow` to when nobody uses it.
- Copy the `claude-code-stable` source from [pvebakery.yaml](../pvebakery.yaml)'s `sources` into your site config.
- Then `enabled: true`, let it launch, and log in once (above).

## Minimum requirements

Not measured for this tree; what the code checks and what the tree sets (Debian 13 cloud image parent):

| What | Size |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 16 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (42 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | Each slot's 16 GiB root disk (two slots: 32 GiB) and the 20 GiB data volume, with a replica of the running slot's root disk and of the volume on every other node (a slot that's retired loses its replication jobs) |
| Guest | 2 cores, 4096 MiB |
