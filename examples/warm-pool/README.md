# warm-pool

A dispatcher and a pool of one-shot worker VMs: each job runs in a worker of its own, which is then rolled back to a
clean snapshot before it's used again. Here a job is a prompt, answered by Claude Code running headless (`claude -p`)
and free to run any command it likes. pvebakery builds the image, makes the workers and replaces them without cutting
off a job. The dispatcher is a toy, one Python file that takes jobs from a directory, so the example needs no other
service: replace it with your own (a PR reviewer, a build queue) and keep its half of the contract. A complete tree of
its own.

OS: Debian 13 (the genericcloud image); not built on Ubuntu.

**Not run on a real node yet.** The tree passes `pvebakery check`, and the dispatcher's logic is tested with a fake
Proxmox VE API and fake workers (`tests/test_warm_pool_example.py`). The API calls, privileges and Claude Code's flags
are from Proxmox VE's source and Anthropic's documentation (2026-12-24). Try it with a harmless job first.

| File | What |
|---|---|
| `components/claude-code/1.0.0.yml` | As in `claude-remote`: Claude Code from Anthropic's signed apt repository, pinned to the version the recipe resolved, never updating itself |
| `components/warm-pool/1.0.0.yml` | Both roles (`components/warm-pool/1.0.0/`): the dispatcher `warm-pool.py` and its unit, the worker's `warm-pool-job.sh` and sshd settings, the launch script |
| `recipes/warm-pool/1.0.0.yml` | `kind: vm`, Debian 13, Claude Code at `{resolve: claude-code-stable}`, then both roles |
| `infrastructure/default.yml` | As in `hello`. Its build instances also reach `downloads.claude.ai`, and pvebakery's runner node reaches it to resolve the version |
| `distribution/every-node.yml` | As in `hello` |
| `pipelines/warm-pool.yml` | Rebuilt when Claude Code's stable channel, the Debian parent or a Debian security fix has something new, and at 14 days at the latest |
| `launch-templates/warm-pool-dispatcher.yml` | The dispatcher: `two-slots` (VMs 9101 and 9102) with a 4 GiB `dataVolume` for the jobs, the pool's secrets, an `idleCheck`, a 01:00-05:00 window. Disabled until you've set it up |
| `launch-templates/warm-pool.yml` | The workers: `warm-pool`, VM 9111 on node1 and 9112 on node2. Disabled until you've set it up |

One recipe makes both, because `check` requires a warm pool's `dispatcher` to be a launch template of the workers' own
recipe. The launch template picks the role by the files it writes: the dispatcher's service starts only where its
config file is, and sshd only where a worker's key is.

## How a job runs

```mermaid
sequenceDiagram
  participant P as pvebakery
  participant D as dispatcher
  participant W as worker
  participant A as Proxmox VE API
  P->>W: made from the image, snapshot clean
  P->>D: pool.json: the workers it may use
  D->>A: roll back to clean, start
  Note over D,W: ready
  D->>W: over SSH: the model token and the prompt, on stdin
  W-->>D: the answer
  D->>A: roll back to clean, start
```

A worker takes a job only after a rollback that this dispatcher process saw finish. That one rule covers a worker it
hasn't seen before, a job cut off by a crash or a reboot, and a failed rollback: that worker gets no job, and its
rollback is tried again a minute later (the state file says `reset failed`, the service's journal says why). A worker
that has gone down since (its node restarted: workers don't start at boot) is noticed when it's next given a job: the
job waits for a worker that answers, and the rollback starts that one again.

**Letting a worker go.** Every 2 seconds, jobs running or not, the dispatcher reads `pool.json` and then rewrites
`/run/warm-pool/state.json`, which lists each worker still in the pool file or still busy with a job or its reset.
To replace a worker, pvebakery takes it out of `pool.json` and waits up to an hour for a newer state without it
([docs/tree.md](../../docs/tree.md#warm-pool)). So a job may take 30 minutes and its reset 15 (`JOB_LIMIT`,
`RESET_LIMIT`): keep their sum well under the hour if you change them. A worker whose rollback failed is let go once
it's out of the pool file, as no job is using it; pvebakery then destroys it and makes a new one.

**A refresh.** The dispatcher moves to a new image in its window, when `warm-pool idle` says no job or reset is
running. The data volume goes with it, and with that the waiting jobs and all results. The new slot has a new SSH key,
so pvebakery makes every worker again for it, one at a time, and jobs wait until the first is ready. The workers have
no window: when a new image is there but the dispatcher has to wait (busy, or outside its window), they move to it at
once, one at a time, each after its job, and are made again when the dispatcher follows. Refresh the two by name
together, `pvebakery refresh warm-pool-dispatcher warm-pool`: a new dispatcher slot has no workers until the pool's own
refresh, by name or at the next scheduled run. A slot without
the data volume never dispatches, so the two slots never compete, nor does an old one started by hand. A job that
starts between the last idle check and the old slot's stop (up to a few minutes), or that `refresh --force` cuts off,
is run again from the beginning by the new slot, as after a crash: **a job can run twice**.

## Trust boundaries

A job is code nobody reviewed: the prompt may be hostile, and so may anything it makes Claude read. Assume it takes
over its worker, as root.

| Guest | Holds | For how long |
|---|---|---|
| Dispatcher | The API token (roll back, start and stop the workers, nothing else), the model token, the SSH key to the workers, every prompt and result | Always |
| Worker, waiting | The dispatcher's public key and its own host key | Until pvebakery makes it again |
| Worker, on a job | Also that job's prompt and **the model token** | Until a rollback succeeds: a job stopped at its time limit runs on in the worker until then |

- **What a job can take: the model token.** The dispatcher sends it on SSH's stdin, so it's in no argument and no
  file, but Claude Code needs it in its environment, and the job runs as the same user: it can read the token and
  send it anywhere the worker can reach. The rollback erases the worker's copy, not one that got out. The token is from
  `claude setup-token`: it lasts a year and spends your plan's usage, but can't open Remote Control sessions or your
  claude.ai connectors ([Claude Code docs](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token)).
  Restrict where workers can connect (below), and use an account whose usage you can afford to lose.
- **What else it can take: its worker's SSH host key**, which is in the `clean` snapshot and so stays the same until
  pvebakery makes the worker again. With it, a later hostile job in another worker on the same network segment could
  pose as this one and be sent its next job and the model token. Isolating the workers from each other prevents that.
- **What it can't take:** the API token and the dispatcher's SSH private key, which are never in a worker. What it
  changes in the worker, on disk or in memory, is gone at the rollback, which the worker itself has no part in.
- **Its answer is untrusted too.** The dispatcher stores it, up to 4 MiB, and never interprets it. Do the same.
- **Why the workers are VMs.** A container shares its node's kernel, so one kernel exploit in a job would be root on
  the node, with the cluster's secrets and every other guest. A VM puts the hypervisor in between.
- **Why the dispatcher runs no jobs,** though it has Claude Code installed: it holds the secrets.

Your firewall decides the rest. Put the workers on a network of their own (`network.vlan`):

| From | To | |
|---|---|---|
| Dispatcher | Workers, TCP 22; the API's node, TCP 8006 | Allow |
| Workers | `api.anthropic.com`, TCP 443, your DNS and DHCP, and only what your jobs need | Allow |
| Workers | The Proxmox VE nodes, the dispatcher, each other, the rest of your network | **Block** |
| Anything | The dispatcher (it listens on nothing) | Block |

A router's or firewall's rules don't see traffic between two workers on one VLAN. On one node, a Proxmox VE SDN VNet
with **Isolate Ports** as `network.bridge` keeps them apart; across nodes, its VNet firewall does
([Proxmox VE docs](https://pve.proxmox.com/pve-docs/chapter-pvesdn.html)). Not tried with this example.

## Before you enable it

1. **The API user**, on a node as root. The role is all a rollback needs: `VM.Audit` to find the worker and read its
   status, `VM.Snapshot.Rollback`, and `VM.PowerMgmt` to stop and start it. pvebakery grants it on each worker (the
   template's `acl`); you grant nothing else. `--privsep 0` gives the token its user's own rights, as pvebakery's entry
   names the user.

   ```sh
   pveum role add WarmPoolReset --privs "VM.Audit VM.PowerMgmt VM.Snapshot.Rollback"
   pveum user add warm-pool@pve
   pveum user token add warm-pool@pve dispatcher --privsep 0   # shows the token's value once
   ```

2. **The secrets**, two files in the site config's `secrets.dir`: `warm-pool-pve-token` (the value above) and
   `warm-pool-claude-token` (what `claude setup-token` prints, run on your own machine).
3. **`warm-pool-dispatcher.yml`**: `vmids`, `node`, `network` and `macs`; in `files`, a node's API URL and the contents
   of `/etc/pve/pve-root-ca.pem`. The dispatcher verifies the API's certificate against that CA, so use a name or
   address the node's certificate has (its host name or IP address). If your nodes have a certificate from another CA,
   put that CA there.
4. **`warm-pool.yml`**: the `workers` rows (for a single node, both on it or one row), `network`, and `fromAddresses`,
   the two dispatcher slots' addresses. Every slot and worker needs a DHCP reservation; a new worker
   not on its row's address fails the refresh, which stops there.
5. Copy the `claude-code-stable` source from [pvebakery.yaml](../pvebakery.yaml)'s `sources` into your site config.
6. Set `enabled: true` in both, build the image (`pvebakery run warm-pool`), then
   `pvebakery refresh warm-pool-dispatcher warm-pool`: the dispatcher first, then the workers. By name, so it doesn't
   wait for the window; a scheduled run outside it would skip the dispatcher and fail the pool for want of one.

The dispatcher reads its config when it starts: after changing one of its `files`, run
`qm guest exec VMID -- systemctl restart warm-pool` once a refresh has written it. That cuts off running jobs, which
then run again.

## Give it a job

On the node the dispatcher runs on, as root, with `VMID` its active slot (9101 or 9102):

```sh
echo 'Which Debian release is this machine? Check, then answer in one line.' |
  qm guest exec VMID --pass-stdin 1 -- /usr/local/bin/warm-pool submit first
qm guest exec VMID -- ls -l /data/jobs                # first.prompt, first.running, then first.result or first.failed
qm guest exec VMID -- cat /data/jobs/first.result
qm guest exec VMID -- cat /run/warm-pool/state.json   # what each worker is doing
```

`qm guest exec` prints JSON, with the text in `out-data`. The service's log is `journalctl -u warm-pool` in the guest.

Results stay until you delete them, and fill the 4 GiB data volume if you don't. A job whose output can't be written
ends as `.failed`, holding its prompt instead of the output, and the log says why. Make room, remove that file, then
submit the job again.

The paths under `/etc/pvebakery` are the site config's `guest.config_dir` default, and the component's
`/tmp/pvebakery-components/warm-pool/` is `naming.component_dir`'s: a site that changes either edits those too.

## Minimum requirements

Not measured: what this tree sets.

| What | Size |
|---|---|
| Build and test instances (`infrastructure/default.yml`) | 2 cores, 2048 MiB as shipped |
| Root disk (`rootDiskGiB`) | 16 GiB |
| Free space in pvebakery's storage | 10 GiB plus twice `rootDiskGiB` on the build node (42 GiB here), 10 GiB plus `rootDiskGiB` on the runner if it isn't the build node |
| Disk storage (`storage.disk`) | Must support snapshots. The dispatcher's two 16 GiB slots and 4 GiB data volume on its node; 16 GiB per worker, plus what a job writes on top of its snapshot |
| Dispatcher | 1 core, 1024 MiB |
| Each worker | 2 cores, 4096 MiB, running all the time |
