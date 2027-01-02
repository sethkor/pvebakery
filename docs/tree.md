# The tree

The tree is a directory of YAML documents that says what pvebakery builds and runs: components, recipes,
infrastructure and distribution configurations, pipelines, launch templates and launch hooks. It is normally a git
checkout; the site config's `tree` (or `--root`) points at it ([config.md](config.md#tree)). `pvebakery check`
validates every document and every reference between them, and the commands that build or refresh run the same check
first and stop on any error. Unknown keys are refused, naming the file; one run reports every problem it finds. A
component or recipe version is immutable: a change is a new version. This page lists every key `check` accepts
(lib/pvebakery/schema.py). How the parts fit together is in [design.md](design.md).
The [examples](../examples/) are real trees that pass `check`;
the repository's `tests/fixtures/tree` (not in the release tarball) adds the cases the examples don't show (a warm
pool, a launch hook).

Some rules apply to every document:

- Each file's `name` must equal its file name (or, for components and recipes, its directory name). Names are
  lower-case letters, digits and `-`, 1 to 63 characters, starting with a letter or digit.
- Versions are `x.y.z` with no leading zeros (`1.0.0`, `1.10.2`).
- Each file is one YAML mapping, read strictly: a key written twice in one mapping, or an alias, is refused.
- No file in the tree's directories (apart from `.md` files and comment lines) may name the `local` storage
  (`local:import`, `local:vztmpl`, `local:snippets`, `storage: local`) or `/var/lib/vz`. Everything lives in the
  storage the site config names.

## Components

`components/<name>/<x.y.z>.yml`. A component is an AWSTOE document. pvebakery runs a subset of AWSTOE: the keys and
actions below, and nothing else. See [hello/components/hello/1.0.0.yml](../examples/hello/components/hello/1.0.0.yml)
and [github-actions-runner/components/github-actions-runner/1.0.0.yml](../examples/github-actions-runner/components/github-actions-runner/1.0.0.yml).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | The component's name, as its directory |
| `schemaVersion` | yes | `1.0` |
| `description` | no | Free text |
| `parameters` | no | A list of one-key mappings, `- <param>: {type: string, default: …, description: …}`. `type` is required and must be `string`. `default` (a string: quote numbers) and `description` are optional. A name may be declared once |
| `phases` | yes | A non-empty list of phases, each `{name, steps}` |
| `phases[].name` | yes | `build`, `validate` or `test`, each at most once |
| `phases[].steps` | yes | A non-empty list of steps |
| `steps[].name` | yes | Letters, digits, `_` and `-`, starting with a letter or digit, up to 128 characters. Unique within the phase. `files` is reserved |
| `steps[].action` | yes | `ExecuteBash`, `CreateFile`, `CreateFolder`, `SetFilePermissions` or `Reboot` |
| `steps[].inputs` | yes | The action's inputs (below) |
| `steps[].onFailure` | no | `Abort` (default), `Continue` or `Ignore`. `Continue` and `Ignore` both log the failure and carry on with the next step. A step that times out always aborts the build. A step that aborts it is named in the ❌ with the path of its log on the node that ran the pipeline, which has all of it, then at most 8 lines of its output: stdout's last lines (apt's and dpkg's progress left out: apt runs dpkg on a pseudo-terminal, so dpkg's and a package script's errors are on stdout; when stdout has nothing else, its last lines are kept all the same, so a step that timed out mid-install still names the package it was setting up: its tail with stderr empty, else its last 2 lines), then `--- stderr ---` and stderr's. Those lines go to the alert channel as they are, so a step shouldn't print a secret on either stream |
| `steps[].timeoutSeconds` | no | A positive integer, default `7200`. `-1` means 24 hours |
| `steps[].maxAttempts` | no | An integer ≥ 1, default `1`. A failed step is run again up to this many times in all |

**Phases.** `build` and `validate` run in the build instance, in recipe order, one phase across all components before
the next. `test` runs in a separate test instance made from the exported image, followed by the launch templates'
`baked` health checks (see [Launch templates](#launch-templates)).

**Actions and their inputs.**

| Action | Inputs | What it does |
|---|---|---|
| `ExecuteBash` | `{commands: [<string>, …]}`, a non-empty list | Runs the commands as one bash script with `set -euo pipefail`: it stops at the first command that fails, and stderr names that command's line. In a VM recipe every step must be ASCII once its parameters are filled in (this action's commands, and every value a file action writes into its script: `path`, `content`, `permissions`, `owner`, `group`), as must every shell command a launch template runs in a VM (`healthCheck`, `launchCommand`, `handoverCheck`, `idleCheck`): the guest agent takes nothing else. `check` refuses one before any instance exists, naming the character and its line (in a step, its line in `commands` or in the input's value), with the recipe's values and the defaults filled in; a `resolve:` source's value is known only at build time, when the step fails naming the character and its line in the generated script (for `ExecuteBash`, the command's line + 2). A component's files are exempt (they're uploaded as base64), and a container takes any bytes. |
| `CreateFile` | A non-empty list of `{path, content, permissions, owner, group, overwrite}` | Writes `content` to `path`. With `overwrite: false` an existing file is left alone |
| `CreateFolder` | A non-empty list of `{path, permissions, owner, group}` | `mkdir -p` |
| `SetFilePermissions` | A non-empty list of `{path, permissions, owner, group, recursive}`; `permissions` required | `chmod` (`chmod -R` with `recursive: true`), then `chown` if `owner` or `group` is given |
| `Reboot` | `{delaySeconds: <int ≥ 0>}`, or `{}` | Waits `delaySeconds`, then reboots the instance. A Reboot step takes no `onFailure`, `timeoutSeconds` or `maxAttempts` |

Every action and launch-template command in a VM runs under umask 022, as in a container, whatever the guest agent's own (Rocky Linux 10's is 0077): a `CreateFile` or `CreateFolder` without `permissions` makes a file 0644 and a directory 0755. Give `permissions`, or a `chmod` or `umask` in the command, for anything that must be private.

Every entry of a file action needs an absolute `path`. `check` checks only `path` (and `permissions` for
`SetFilePermissions`), and in a VM recipe that those five values are ASCII (above); the other entry keys are AWSTOE's
and are checked by `awstoe validate` in CI, not by `check`. Keys pvebakery doesn't use are ignored at build time.

**Parameters and placeholders.** `{{ name }}` anywhere in a step's inputs is replaced by the parameter's value: the
recipe's value, else the component's `default`. `check` refuses a placeholder that names an undeclared parameter, and
a recipe that leaves a parameter with no default unset. A placeholder with a dot in it (AWSTOE's built-in variables,
`{{ build.x.outputs.stdout }}`) is refused: pvebakery has no built-in variables.

**Component files.** An optional directory `components/<name>/<x.y.z>/` beside `<x.y.z>.yml` holds files for that
version. Before each phase that has steps (and again after a `Reboot`), pvebakery packs them and unpacks them in the
instance at `<naming.component_dir>/<name>/` (default `/tmp/pvebakery-components/<name>/`), owned by root, mode 0755
if the owner could execute the file, else 0644. The seal empties `/tmp`, so they are not in the image unless a step
installs them. Rules: plain files and directories only (no symbolic or hard links); the version must have its `.yml`;
the archive must be at most 1 MiB as base64. The seal clears
`/var/log` too: a VM image's files there are emptied and a container's deleted, so don't put content there.

### Two things a component should get right

Neither shows up in a build: the image builds, tests and launches, and the problem appears later, on the running guest.

**A VM's clock.** A VM keeps time from its host at boot (kvm-clock), but drifts after that unless something corrects
it. The cloud images' own time client (systemd-timesyncd or chrony) does that over NTP, which is UDP port 123 to a
server on the internet. Where your firewall lets that out, there's nothing to do. Where it doesn't (a locked-down
VLAN, an egress allowlist of web ports only), the client keeps timing out without any error you'd notice, and the
guest's clock slowly drifts. TLS, tokens and logs depend on that clock. The fix needs no network: let the guest take
its time from the Proxmox host over the KVM PTP clock (the `ptp_kvm` module gives the guest `/dev/ptp0`), with chrony
reading that and nothing else. The host must keep good time itself (Proxmox VE runs chrony by default). A component
for a Debian VM (not in the examples, which assume NTP is allowed out; on another OS, its validate and test phases
show whether it works):

```yaml
name: time-from-host
description: The clock from the Proxmox host (ptp_kvm and chrony); no NTP on the network
schemaVersion: 1.0
phases:
  - name: build
    steps:
      - name: Install
        action: ExecuteBash
        inputs:
          commands:
            # chrony replaces systemd-timesyncd (the package removes it)
            - export DEBIAN_FRONTEND=noninteractive
            - apt-get -o DPkg::Lock::Timeout=600 update -q
            - apt-get -o DPkg::Lock::Timeout=600 install -y -q --no-install-recommends chrony
      - name: Config
        action: CreateFile
        inputs:
          - path: /etc/modules-load.d/ptp_kvm.conf
            content: |
              ptp_kvm
            permissions: "0644"
            overwrite: true
          # The whole file: no pool, server, peer or sourcedir line, so chrony sends nothing on the network, and
          # cmdport 0 opens no port (chronyc still works locally)
          - path: /etc/chrony/chrony.conf
            content: |
              refclock PHC /dev/ptp0 poll 2
              makestep 1 3
              driftfile /var/lib/chrony/chrony.drift
              cmdport 0
              logdir /var/log/chrony
            permissions: "0644"
            overwrite: true
      - name: Enable
        action: ExecuteBash
        inputs:
          commands:
            - systemctl enable chrony.service
  - name: validate
    steps:
      - name: Checked
        action: ExecuteBash
        inputs:
          commands:
            - test "$(systemctl is-enabled chrony.service)" = enabled
            - test ! -e /usr/lib/systemd/systemd-timesyncd
            - test -z "$(grep -E '^[[:space:]]*(pool|server|peer|sourcedir)[[:space:]]' /etc/chrony/chrony.conf)"
            - test -s /etc/modules-load.d/ptp_kvm.conf
            - test -n "$(find /lib/modules -name 'ptp_kvm.ko*')"
  - name: test
    steps:
      - name: Synced
        action: ExecuteBash
        timeoutSeconds: 180
        inputs:
          commands:
            # On a node, the module gives /dev/ptp0 and chrony selects it (#* PHC0) within two minutes
            - test "$(cat /sys/class/ptp/ptp0/clock_name)" = "KVM virtual PTP"
            - test "$(systemctl is-active chrony.service)" = active
            - for i in $(seq 30); do chronyc -n sources > /tmp/sources; grep -q '^#\* PHC0' /tmp/sources && break; sleep 4; done
            - cat /tmp/sources
            - grep -q '^#\* PHC0' /tmp/sources
```

Put it in a recipe's `components` like any other. The validate phase makes a build fail if a later component brings
timesyncd or a network source back. A container needs none of this: it shares the host's kernel, so it has the
host's clock.

**A container's network at boot.** A unit with `Wants=` and `After=network-online.target` waits until the guest has an
address, not until names resolve. In a container that target is reached almost at once, often before DNS answers, so a
oneshot that fetches something at boot (a secret, a config, a package) can fail its first try. With a long
`RestartSec` (minutes), the guest then runs without what it fetched for that long after any boot where the first try
fails, and a guest with nothing to fall back on is broken until the retry. Either wait for the name in the script
first, for a minute or two (`for i in $(seq 60); do getent hosts example.com >/dev/null && break; sleep 2; done`, with
your own host name), or retry quickly (`Restart=on-failure` with `RestartSec=5s`; `RestartSteps=` and
`RestartMaxDelaySec=` slow the retries down later, systemd 254 and later). A VM can hit the same thing, less often. A
service that only listens (like `hello`'s) needs neither: `After=network.target` is enough for it.

## Recipes

`recipes/<name>/<x.y.z>.yml`. A recipe is a parent image and an ordered list of component versions. See
[hello/recipes/hello/1.0.0.yml](../examples/hello/recipes/hello/1.0.0.yml) and
[github-actions-runner/recipes/github-actions-runner/1.0.0.yml](../examples/github-actions-runner/recipes/github-actions-runner/1.0.0.yml).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | The recipe's name, as its directory |
| `version` | yes | `x.y.z`, as its file name |
| `description` | no | Free text |
| `kind` | yes | `vm` or `lxc` (an unprivileged container) |
| `parent` | yes | `debian-13-genericcloud` (Debian 13), `ubuntu-24.04-server-cloudimg` (Ubuntu 24.04 LTS), `ubuntu-26.04-server-cloudimg` (Ubuntu 26.04 LTS), `almalinux-10-genericcloud` (AlmaLinux 10), `rocky-10-genericcloud` (Rocky Linux 10) or `alpine-3.25-cloudinit` (Alpine 3.25) for `kind: vm`, `debian-13-standard` (Debian 13), `ubuntu-24.04-standard` (Ubuntu 24.04 LTS), `ubuntu-26.04-standard` (Ubuntu 26.04 LTS), `almalinux-10-standard` (AlmaLinux 10), `rocky-10-standard` (Rocky Linux 10) or `alpine-3.24-standard` (Alpine 3.24) for `kind: lxc`. pvebakery downloads and verifies the parent itself |
| `components` | yes | A non-empty list, run in order |
| `components[].name` | yes | A component's name |
| `components[].version` | yes | One of its versions; the file must exist |
| `components[].parameters` | no | A mapping `{<param>: <value>}`. Each key must be a parameter the component declares. A value is a string (quote numbers: `port: "8080"`) or `{resolve: …}` (below) |
| `rootDiskGiB` | yes | A positive integer: the root disk of the build and test instances and the image. A guest's root disk is this or its launch template's `rootDiskGiB`, whichever is larger. A build needs 10 GiB plus twice this free on its build node, and 10 GiB plus this on the runner when that's another node |
| `baselineSkip` | no | A list of file patterns the integrity baseline leaves out (below) |
| `keepSnapd` | no | `true` or `false` (default). Only for a parent whose images ship snapd (`ubuntu-24.04-server-cloudimg`, `ubuntu-26.04-server-cloudimg`); `check` refuses it on any other. Below |
| `keepAutoUpdates` | no | `true` or `false` (default): keep the parent's own automatic updates. Below |
| `keepCockpit` | no | `true` or `false` (default): keep Cockpit's web console socket as the parent and components leave it. Only for an AlmaLinux or Rocky Linux VM parent (`almalinux-10-genericcloud`, `rocky-10-genericcloud`); `check` refuses it on any other. Below |
| `keepKdump` | no | `true` or `false` (default): keep kdump and the kernel command line's `crashkernel=` as the parent and components leave them. Only for an AlmaLinux or Rocky Linux VM parent (`almalinux-10-genericcloud`, `rocky-10-genericcloud`); `check` refuses it on any other. Below |
| `agentPermissive` | no | `true` (default) or `false`: with `false`, the image's guest agent is the package's again (its allow-list, without `guest-exec`, and its confined SELinux domain). Only for an AlmaLinux or Rocky Linux VM parent (`almalinux-10-genericcloud`, `rocky-10-genericcloud`); `check` refuses it on any other, and refuses `false` with any launch template but a `template` one. The image's manifest records `agentPermissive: false`. Below |
| `expectsSecrets` | no | A list of the secrets the image's software reads, each the name a launch template's `secrets` gives it in `<guest.config_dir>/secrets/` (letters, digits, `_ . -`, starting with a letter, digit or `_`; none named like a directory of code), each once. `check` fails a `two-slots` or `same-identity` launch template that runs this version and doesn't supply each one ([Expected secrets](#expected-secrets)), so a new version that needs a new secret is caught before any refresh. Recorded in each image's manifest. Not compared with a pipeline's `testSecrets` (the test phase checks what the image alone makes true), nor with a `warm-pool` or `template` launch template (neither has `secrets`) |

**Resolved parameters.** A parameter value may be `{resolve: <source>}`, `{resolve: <source>, field: <field>}` or
`{resolve: <source>, pin: <version>}`:

- `resolve` names one of the site config's `sources` ([config.md](config.md#sources)). The built-in parents and the
  security indexes can't be named.
- `field` picks what of the source's result is filled in. Default `version`. An `apt` source has only `version`; a
  `github-release` source has `version` and `sha256`.
- `pin` (a string) fills in that version instead of the current one. While the source's current version differs from
  the pin, the build fails at setup, once per new release: bump the pin (and any hash beside it) in a new recipe
  version.
- `pin` and `field` don't go together.

The image's manifest records each resolved value. A recipe's sources are its parent and every source it resolves; with
`startCondition: dependency-updates-available`, a new version of any of them makes its pipeline due.

**`baselineSkip`.** Files a recipe's guests write after the build (from their launch or their own services), so an
integrity audit doesn't report them as drift. The rules (`config.skip_pattern_problem`):

- An absolute path. Each directory and the file name is letters, digits, `_ . -` and the wildcards `*` and `?`; a
  directory can't start with `.`, and the file name can't be `.` or `..`.
- It must be under `guest.config_dir` (default `/etc/pvebakery`, [config.md](config.md#guest)), named literally:
  wildcards only in the directories below it and the file name.
- No directory below `config_dir` in it may be named `bin`, `sbin`, `lib`, `lib32`, `lib64`, `libx32` or `libexec`
  (in any case).

`*` matches any run of characters and `?` any one, a leading `.` too (`app/*/*` skips `app/.git/config`), but neither
ever matches `/`: a wildcard directory stands for exactly one level, so `/etc/pvebakery/app/*/*` skips
`app/keys/repo1` and `app/state/x.json`, but neither `app/top.json` (one level up) nor `app/a/b/c` (one down); add
`app/*/*/*` for a third level. There's no recursive `**` (it's the same as `*`). And no pattern ever skips a file
under a directory named like code, whatever a wildcard matched: `app/*/*` leaves `app/lib/mod.py` in the baseline, so
an audit still checks it, and `app/*` leaves the entry `app/lib` itself in (it could be a symlink to code elsewhere).

Examples: `baselineSkip: [/etc/pvebakery/app/state/*]`, or for a tree a launch hook writes,
`[/etc/pvebakery/app/*/*, /etc/pvebakery/app/*/*/*]`. The baseline already skips `<config_dir>/*` and
`<config_dir>/secrets/*` (not `<config_dir>`'s own entry, which every build makes 0755 and root's, so an audit sees a
`chmod` or `chown` of it); a pattern reaches the levels below. A changed list takes effect from
the next build.

A launch hook pushes data only. Code it would write after the build (modules, scripts, anything root runs or loads)
belongs in the image, built by a component, so the baseline covers it: rebuild, don't patch. A skip refuses a
directory named like code, but it can't tell code from data otherwise: whatever a pattern matches goes unaudited.

**`keepSnapd`.** The Ubuntu cloud image ships snapd, which refreshes its snaps by itself: an image would then change
on every guest without a rebuild, and drift from its baseline. So after the build phases the build purges snapd (and
`/snap`, `/var/snap`, `/var/lib/snapd`), unless the recipe sets `keepSnapd: true`. If the purge would also remove
another package (one a component installed that needs snapd), the build fails at "no in-place updates" instead:
set `keepSnapd: true`, or drop what needs it. With `keepSnapd: true` snapd stays as the image has it, auto-refresh
included; holding its refreshes (`snap refresh --hold`) is then the recipe's own job, in a component.

**`keepAutoUpdates`.** pvebakery's model is rebuild, not patch: a security fix reaches a guest as a new image and a
refresh, so the build takes out everything that would update a guest by itself (unattended-upgrades, apt's timers
and, on Ubuntu, its fetchers and new-release prompt; on AlmaLinux and Rocky Linux, dnf-automatic's and
dnf-makecache's timers, and PackageKit's offline update, `packagekit-offline-update.service`, which applies a prepared
update at a reboot; on Alpine, `apk-cron`, a daily `apk upgrade`, where it's installed;
[design](design.md)). Set `keepAutoUpdates: true` to keep them
as the parent has them instead. That keeps only what the parent ships: the Ubuntu cloud image and Debian's genericcloud
image both have unattended-upgrades, enabled, so their guests install security updates by themselves; Proxmox's
container templates have none, so there the
flag keeps only apt's timers, which refresh the package lists and install nothing. For guests that should patch
themselves on such a parent, set the flag and install and configure unattended-upgrades in a component. Check your
parent before relying on it. The cost: a guest then changes without a rebuild, so its audit reports drift from the
image's baseline, and what it runs is no longer what the image's manifest and CVE scan describe. The build's own test
instance stops and masks apt's timers (so a test phase's `Reboot` can't start them again), and waits for a run
already started, before its tests and CVE scan, so they test the image as built; the image keeps them. So a test
phase or a baked health check sees them masked (`systemctl is-enabled` answers `masked` there): to check that
updates stay on, test what apt is set to do (`/etc/apt/apt.conf.d/20auto-upgrades`), not the timers' state. snapd is
separate (`keepSnapd`). dnf's timers are held the same way, and on Alpine apk's periodic job is made not executable. A
timer that can only be stopped, not masked (a unit file of a component's own in `/etc/systemd/system`), is said in
the build log (`test-hold-apt`); a periodic job that stays executable fails the test stage.

**kdump on AlmaLinux and Rocky Linux VMs (`keepKdump`).** Their seal disables and masks `kdump.service`, so a guest's
first boot doesn't build a kdump initramfs under `/boot`, which the integrity baseline would report, and removes
`crashkernel=` from every kernel's command line (each boot entry, `GRUB_CMDLINE_LINUX` and `/etc/kernel/cmdline`,
through `grubby`; `GRUB_CMDLINE_LINUX_DEFAULT`, which `grubby` leaves alone, directly), so a guest doesn't reserve
memory for a crash kernel it never loads. The seal runs after the components, so it masks a kdump a component installed
or enabled too, and the build log says so only in the seal's own lines. A component that writes its own
`/etc/systemd/system/kdump.service` fails the seal, since that unit can't be masked. With `keepKdump: true` neither
happens: kdump and `crashkernel=` stay as the parent and the components left them (enabled, on EL's cloud images), and a
guest's first boot then writes kdump's initramfs under `/boot`, which every guest's audit then reports: no recipe
setting skips it, since `baselineSkip` takes only paths under `guest.config_dir`. Container templates and the other
families' images have no mask, so `check` refuses the flag there ([design](design.md#build)).

**`agentPermissive`.** To drive a build, pvebakery lifts an AlmaLinux or Rocky Linux agent's packaged allow-list,
which leaves out `guest-exec`, and makes its SELinux domain (`virt_qemu_ga_t`) permissive, and both stay in the image,
since a launch and a refresh drive every guest through its agent too ([threat model](threat-model.md)). A recipe whose
guests nothing drives that way can set `agentPermissive: false`: the seal then puts the package's allow-list back
(the upgraded package's, from its `.rpmnew`, when the build's upgrade changed it; the build log says so) and
removes the permissive module (without reloading the policy, so the rest of the build still runs), so the image's
guests boot with the agent as the package ships it. The build's test instance lifts both again for its own phases, as
the build instance did, so the test stage is unchanged. Every launch template that starts guests runs its health
check through `guest-exec`, so `check` refuses the flag with a `two-slots`, `same-identity` or `warm-pool` launch
template; a `template` one, whose Proxmox templates are never started, may use it. The guests made from those
templates, such as a runner manager's linked clones, do boot, and with the package's agent: no `guest-exec`, and
`virt_qemu_ga_t` confined. A manager that drives its clones through `guest-exec` needs the default,
`agentPermissive: true`.

**`keepCockpit`.** Rocky Linux 10's GenericCloud image ships Cockpit with `cockpit.socket` enabled, so every guest
would listen on 9090/tcp for a web console that takes PAM logins. So the AlmaLinux and Rocky Linux VM seal disables
and masks `cockpit.socket` (`cockpit.service` is started only by it), unless the recipe sets `keepCockpit: true`. A
parent without Cockpit gets the mask too, so Cockpit installed in a guest later stays off until its admin runs
`systemctl unmask cockpit.socket` (the login banner's `systemctl enable --now cockpit.socket` alone fails on a masked
unit). Like kdump's, the mask runs after the components, so it also masks a Cockpit a component installed; a component
that writes its own `/etc/systemd/system/cockpit.socket` fails the seal, since that unit can't be masked. With
`keepCockpit: true` the socket stays as the parent and the components left it: enabled on Rocky Linux's image, and
in the build's test instance too. Container templates and the other families' images don't ship Cockpit, so their
seals have no mask and `check` refuses the flag there.

## Infrastructure

`infrastructure/<name>.yml`. Where and how build and test instances run. See
[hello/infrastructure/default.yml](../examples/hello/infrastructure/default.yml).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name |
| `description` | no | Free text |
| `node` | yes | `runner` (the node the site config's `runner` chooses) or a node name. A pipeline whose `node` is neither `runner` nor the node running the build fails at setup |
| `preferredNode` | no | Only with `node: runner`. A node name: builds go there when it is online and has room, else to the runner. With [`jobs.max_builds`](config.md#jobs) above 1 that includes room beside another build: a second one goes to the runner rather than wait, and the runner's memory isn't checked unless another build keeps some there |
| `cores` | yes | An integer ≥ 1 |
| `memoryMiB` | yes | An integer ≥ 256: the build and test instances', VMs and containers alike. 2048 or more for a pipeline on an Ubuntu parent (`check` refuses less for a VM, and every command stops until it's changed; it warns for a container): its test instance's CVE scan (`oscap`) peaked at 980 MiB and was killed out of memory in a 1024 MiB VM (measured 2026-12-11; a 1024 MiB container passed, close to its limit). A scan killed so is recorded as failed, its error naming memory |
| `vmidRange` | yes | `[first, last]`, each 100 to 999999999, `first < last`. Build and test instances take the first free VMID in it. No launch template may use a VMID in any infrastructure's range |
| `network.bridge` | yes | The bridge the instances' one NIC is on: a bridge's or an SDN vnet's name, of the characters Proxmox VE takes (letters, digits, `_ . -`) |
| `network.vlan` | yes | `null` (untagged) or 1 to 4094. Instances get their address by DHCP |
| `terminateOnFailure` | yes | `true` or `false`. `false` keeps a failed build's instances for a look. A test instance that was given `testSecrets` is always destroyed |

Removed keys `logDir` and `network.egress` are refused by name: delete them.

## Distribution

`distribution/<name>.yml`. Every image goes to every online node's `storage.pve_id` storage; this file only sets how
many are kept. See [hello/distribution/every-node.yml](../examples/hello/distribution/every-node.yml).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name |
| `description` | no | Free text |
| `lifecycle.keep` | no | An integer ≥ 2: the newest images kept per recipe (and per parent; of a parent no recipe names, none that `pvebakery cache` recorded) on each node. The smallest `keep` set in any distribution file applies to every recipe whose [pipeline](#pipelines) sets none of its own; 5 when no file sets one. An image a launch template pins, or a guest still runs, is never pruned ([design](design.md#distribution-and-lifecycle)) |
| `lifecycle.recycleDays` | no | An integer from 0 to 365 (default 7): the days an image the lifecycle prunes stays in the runner's recycle bin before it is deleted for good. The smallest value set in any distribution file applies; `0` turns the bin off (and empties it). Pin an image in a launch template to take it back out ([design](design.md#the-recycle-bin)) |

Removed keys `nodes` and `storage` are refused by name: delete them.

## Pipelines

`pipelines/<name>.yml`. A pipeline builds one recipe version on one infrastructure, distributes it, and says when. See
[hello/pipelines/hello.yml](../examples/hello/pipelines/hello.yml) and
[hello-ct/pipelines/hello-ct.yml](../examples/hello-ct/pipelines/hello-ct.yml).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name. `<naming.instance_prefix>-<name>-9999-build` must fit in 63 characters (with the default prefix `bake`, a name of up to 47) |
| `description` | no | Free text |
| `recipe` | yes | `<recipe>/<x.y.z>`; that version must exist. A recipe has at most one pipeline, whatever the version |
| `infrastructure` | yes | The name of an `infrastructure/<name>.yml` |
| `distribution` | yes | The name of a `distribution/<name>.yml` |
| `schedule.startCondition` | yes | `dependency-updates-available` or `expression-match-only` (below) |
| `schedule.maxAgeDays` | yes | 1 to 30. The pipeline is due once its newest build is this many days old |
| `lifecycle.keep` | no | An integer ≥ 0: the newest images of this pipeline's recipe kept on each node, instead of the distribution files' `keep`. `1` keeps no older one to go back to. `0` is for a pipeline that only tests: it builds and tests on the same schedule, but stores no image, and `check` refuses it while a launch template (even a disabled one) names the recipe. After raising it from `0`, a guest waits for the next build ([design](design.md#distribution-and-lifecycle)) |
| `testSecrets` | no | A list of secrets a test phase needs, each a name (letters, digits, `_ . -`, starting with a letter, digit or `_`, as `secrets`) of a file in the site's `secrets.dir`, or `{source: <name>, ref: <ref>, as: <name>}` to read it from a [secret source](config.md#secretssources), checked as a launch template's are (no `{from, as}` form). Each name once. Read before any instance is made, and written only into the test instance at `guest.test_secrets_dir/<name>` (default `/run/pvebakery/secrets`, a tmpfs), never into the build instance or the image. A missing or unreadable file fails the build at setup, recorded; adding it starts a build at the next run. A source entry that fails: below |
| `enabled` | yes | `true` or `false`. A disabled pipeline is skipped by the daily run, `pvebakery run <name>` refuses it, and the dry run shows `disabled (would: …)`. It still counts as the recipe's pipeline for launch templates |

**`startCondition`** (lib/pvebakery/dryrun.py). Either way, a pipeline is due when it was never built, when its
`recipe` names another version than its last build, or when its last build is `maxAgeDays` old.

- `dependency-updates-available` (Image Builder's `EXPRESSION_MATCH_AND_DEPENDENCY_UPDATES_AVAILABLE`): also when a
  source of its recipe (the parent, or a source a parameter resolves) has a new version, or when its parent's
  security index has a fix for a package in the image.
- `expression-match-only`: only the cases above; new source versions and security fixes wait for `maxAgeDays`.

With either, a pipeline whose recipe has a source that can't be resolved waits. A build that failed is not tried again
with the same inputs (recipe, source versions, security fixes, which `testSecrets` files are readable and the refs of
its source entries, the launch templates' `baked` checks); a new input, or `pvebakery run <name>`, retries it. A build
cut short because the runner shut down doesn't count as failed: the next daily run builds it if it's still due.

**A `testSecrets` source entry that can't be read** stops the build before any instance is made, and is never a ❌, as
for a launch template ([config.md](config.md#secretssources)). A temporary failure (exit 75, a timeout, the source
skipped as down) is a setup back-off: the pipeline isn't started again for 6 hours, and the source posts one ⚠️ a day
naming the pipelines it blocked. A permanent one (the ref wrong, revoked or unreadable) is recorded like a missing file,
with one ⚠️ for the pipeline (at most one a day, as when it's retried by hand). Its refs are an input, kept in
`testsecret-refs.json` beside `state.json`: a changed ref retries; a fix made in the manager alone doesn't, so retry it
with `pvebakery run <name>`. The dry run never calls a source.

The removed key `schedule.expression` is refused by name: delete it.

## Launch templates

`launch-templates/<guest>.yml`. A launch template describes a guest made from a recipe's images: where it runs, its
size, network, secrets and files, its health check, and how it is refreshed when a newer image arrives. `refresh`
picks one of four strategies, and the strategy decides which keys the template takes:

| `refresh` | Guest | Example |
|---|---|---|
| `two-slots` | VMs. Two VMIDs used in turn. The new image starts in the free slot; once healthy, the old slot is stopped and kept for rollback. No downtime, except with a `dataVolume` (which moves to the new slot): down for the old slot's shutdown, the new slot's own shutdown (it booted for its baked check) and its boot and health check, plus a few seconds for the move; the MAC and address change | [hello/launch-templates/hello.yml](../examples/hello/launch-templates/hello.yml), [claude-remote.yml](../examples/claude-remote/launch-templates/claude-remote.yml) |
| `same-identity` | One VMID, MAC and data volume for good. The root disk (VM) or root filesystem (container) is swapped in place; a failed health check puts the old one back | [hello-same.yml](../examples/hello/launch-templates/hello-same.yml), [hello-ct.yml](../examples/hello-ct/launch-templates/hello-ct.yml), [runner-persistent.yml](../examples/github-actions-runner/launch-templates/runner-persistent.yml), [labgate.yml](../examples/labgate/launch-templates/labgate.yml), [adguard-home.yml](../examples/adguard-home/launch-templates/adguard-home.yml), [pve-nested.yml](../examples/pve-nested/launch-templates/pve-nested.yml), [home-assistant.yml](../examples/home-assistant/launch-templates/home-assistant.yml), [frigate.yml](../examples/frigate/launch-templates/frigate.yml), [pihole-1.yml](../examples/pihole/launch-templates/pihole-1.yml), [immich.yml](../examples/immich/launch-templates/immich.yml) |
| `warm-pool` | VM workers, each snapshotted `clean`, handed out and rolled back by a dispatcher the site writes | [warm-pool.yml](../examples/warm-pool/launch-templates/warm-pool.yml) |
| `template` | Per node, two VMIDs used in turn, each a Proxmox template VM that is never started, for something else to make linked clones from | [runner-ephemeral.yml](../examples/github-actions-runner/launch-templates/runner-ephemeral.yml) |

A container's recipe (`kind: lxc`) takes `same-identity` only; `two-slots`, `warm-pool` and `template` need a `vm`
recipe.

A `two-slots` refresh takes the running slot as the old one. If neither runs (HA gave up on it, or someone stopped
it), the old one is the slot pvebakery last made active, if it still exists: it's kept for rollback, never the one
replaced, and once the new slot is active it's taken out of HA, not started at boot and no longer replicated. Until
then it's left stopped. A new slot that fails before that is removed (with a `dataVolume`, one whose old slot's
replicas can't be dropped is stopped and kept instead: step 2 [below](#a-two-slots-data-volume)), and the next refresh
tries again (not held). With a `dataVolume`, the old slot is always the one holding it, and a handover that fails once
the volume is moving puts it back and starts the old slot, stopped before or not.

What a launch or refresh does, in order: the guest is made from the image (a container made by `pct create` then gets
the image's own cron and shadow files back, before its first start; a same-identity refresh's new root filesystem gets
what `pct create` would have done: its machine-id deleted, and the image's snakeoil key, if it kept one, replaced by
Proxmox's first-boot unit); secrets and files go in (a container's before its first start, with its host keys); its
sshd is checked to offer them, if any is of another type than `ed25519`; the data volume is mounted; the launch hook
(containers) runs; the launch command runs; the GitHub runner (VMs) is registered; then the health check must pass. A
refresh that fails in the new guest's health check, host key check (its sshd's), data volume, launch command, launch
hook or handover, or whose image file isn't the published one (its sha512 isn't its manifest's), is **held**: not
tried again until the template (or its hook script) changes, a newer image arrives, or a refresh is asked for by name.

### two-slots and same-identity

[hello-dispatcher.yml](../tests/fixtures/tree/launch-templates/hello-dispatcher.yml) in the test tree has every key a
two-slots template may have.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name. Also the guest's tag (`lt-<name>`) and its key in pvebakery's state |
| `description` | no | Free text |
| `recipe` | yes | A recipe name (no version) that a pipeline builds |
| `refresh` | yes | `two-slots` or `same-identity` |
| `vmids` | yes | Two VMIDs for `two-slots`, one for `same-identity`. Each 100 to 999999999, used by no other launch template, and in no infrastructure's `vmidRange` |
| `node` | yes | The guest's home node, where it is made. A guest that HA moved is refreshed where it is |
| `cores` | yes | An integer ≥ 1 |
| `memoryMiB` | yes | An integer ≥ 256 |
| `cpuUnits` | no | An integer from 1 to 10000. The guest's CPU weight (Proxmox's `cpuunits`): its share when the node's CPUs are all busy, not a cap. Left out: Proxmox's default (100) and no drift check. [Who it's weighed against](#cpu-weight) |
| `swapMiB` | no | Containers only. An integer ≥ 0. `0` keeps the container's tmpfs secrets and memory off the node's swap. Left out: Proxmox's default (512) and no drift check |
| `rootDiskGiB` | no | A positive integer. The root disk is this or the recipe's `rootDiskGiB`, whichever is larger |
| `network.bridge` | yes | The NIC's bridge or SDN vnet, by name (letters, digits, `_ . -`) |
| `network.vlan` | yes | `null` (untagged) or 1 to 4094 |
| `network.address` | yes | `dhcp` or `a.b.c.d/nn` (each octet 0-255, `nn` up to 32). `two-slots` needs `dhcp`: both slots run side by side during a swap |
| `network.gateway` | no | `a.b.c.d`. Only with a static `address` (DHCP gives one) |
| `network.mac` | no | Upper-case `XX:XX:XX:XX:XX:XX`. Not for `two-slots`. Left out, Proxmox picks one |
| `network.macs` | no | `two-slots` only, instead of `mac`: two different upper-case MACs, one per VMID in `vmids` order |
| `dataVolume.sizeGiB` | with `dataVolume` | An integer ≥ 1 |
| `dataVolume.mountPoint` | with `dataVolume` | An absolute path of letters, digits and `_ . -`, no `.` or `..` part. Not a system directory: not on or under `/bin`, `/boot`, `/dev`, `/etc`, `/lib`, `/lib32`, `/lib64`, `/libx32`, `/proc`, `/run`, `/sbin`, `/sys`, `/usr`, `/var/lib/apt`, `/var/lib/dnf`, `/var/lib/dpkg`, `/var/lib/rpm`, `/var/lib/systemd`, `/var/lock` or `/var/run`, nor on `/root`, `/tmp`, `/var`, `/var/cache`, `/var/lib`, `/var/log`, `/var/spool` or `/var/tmp` (their subdirectories, such as `/var/lib/<app>`, are fine). A volume that outlives every root disk: a VM's second disk (formatted ext4 once, mounted by label through fstab), a container's `mp1`. With `two-slots` it is handed from the old slot to the new one at each refresh ([below](#a-two-slots-data-volume)), and needs `healthCheck.baked` and no `readBack` |
| `dataVolume.backup` | no | Containers only. `true` or `false`. `true` includes the volume in Proxmox VE's backups of the container; without it a new container's volume is left out. [Backups of a data volume](#backups-of-a-data-volume) |
| `secrets` | no | A list. Each item is a file name in the site's `secrets.dir` (letters, digits, `_ . -`, starting with a letter, digit or `_`), or `{from: <path under secrets.dir>, as: <name>}` for a secret in a subdirectory, or `{source: <name>, ref: <ref>, as: <name>}` for one read from a secret source ([config.md](config.md#secretssources)): `source` one of `pvebakery.yaml`'s `secrets.sources` (so `check` needs the site config), `ref` one line of at most 1024 characters, no control characters, never starting with `-`. Each is written to `<guest.config_dir>/secrets/<name>` in the guest (directory 0700, file 0600, root). Each name in the guest once, and none named like a directory of code (`bin`, `sbin`, `lib`, `lib32`, `lib64`, `libx32`, `libexec`, any case): the baseline never skips such an entry, so every audit would report it. `check` does not look for the files or run a source: a launch or refresh reads them all before it changes the guest, so a missing or unreadable file fails it (❌, not held), and a source that fails posts a ⚠️ once a day, with the guest that runs now untouched either way |
| `secretsSuppliedElsewhere` | no | A list of names the recipe version's `expectsSecrets` lists and `secrets` doesn't supply, because something else puts them in `<guest.config_dir>/secrets/`: a `launchHook`, or the image's own code (from its data volume, say: a data volume can't be mounted under `/etc` itself). Each once. `check` refuses a name the recipe version doesn't expect, or one `secrets` supplies too. See [Expected secrets](#expected-secrets) below |
| `files` | no | A list of world-readable files (0644) written at launch, and rewritten on a running guest when the template's text changes. Each is `{path, content}` or `{path, knownHost, from}`. Below `guest.config_dir`, no part of the path may be named like a directory of code (as for `secrets`) |
| `files[].path` | yes | An absolute path, not `<guest.config_dir>/secrets` or under it (that is what `secrets` is for). Each path once |
| `files[].content` | one of | The file's text |
| `files[].knownHost` + `files[].from` | one of | A host name with a domain (`git.example.com`) and a `.pub` file in `secrets.dir`: the file is the line `<knownHost> <key>`, the key of any of the [types](#ssh-key-types) |
| `healthCheck.baked` | one of | A shell command: what the image alone makes true. The build's test stage runs it too, for every launch template of the recipe, enabled or not, and a failure fails the build |
| `healthCheck.command` | one of | A shell command: what only the launch makes true (secrets, files, data volume, hook, runner). A launch or refresh runs `baked` then `command`; both must pass, within 12 tries of up to 60 s, 10 s apart. `healthCheck` needs at least one of the two |
| `healthCheck.logPassing` | no | `true` or `false` (default). `true`: a passing try's last line on stderr is logged ("health check passed, and said: …", up to 200 characters), so a check can pass and still say what an operator should read; the check must then print no secret on stderr. Off, nothing a passing check prints is logged |
| `launchCommand` | no | A shell command run as root in the guest after its secrets, files and data volume (for example, to start services that need them). 120 s; a failure fails the launch |
| `pin` | no | An image file of this recipe, `<naming.image_prefix>-<recipe>-<x.y.z>-<n>.qcow2` (VM) or `.tar.zst` (container). The guest runs it instead of the newest image, and it is never pruned |
| `guestName` | no | 2 to 42 lower-case letters, digits and `-`, starting with a letter and not ending with `-`. The guest is named `<guestName>-<vmid>` (default `<name>-<vmid>`); cloud-init makes that a VM's hostname, so it's 63 characters at most (not checked for a container with its own `hostname`, nor for template VMs, which never start): a template with a long `name` needs a `guestName` |
| `hostname` | no | Same-identity containers only. Same format as `guestName`, unique across templates. The container's hostname at a fresh launch instead of `<guestName>-<vmid>`. A refresh keeps the existing one |
| `hostKey` | no | Containers only. The container's SSH host key: a file name in `secrets.dir` (not ending `.pub`) for an `ed25519` one, or a list of one or two `{name, type}` with different names and types ([key types](#ssh-key-types)). Made there, with its `.pub`, at the first launch or swap that names it, and never made again while the file is there, so a key of another type needs a new name; written into every new root filesystem as the only host keys sshd offers. Two are for a [rotation](#rotating-a-containers-host-key) |
| `launchHook` | no | Same-identity containers only. The name of `launch-hooks/<name>.sh` (`[a-z][a-z0-9-]{0,40}`), which must exist. See [Launch hooks](#launch-hooks) |
| `readBack` | no | `two-slots` VMs only. A list of `{from, to}`, each with an optional `type`: `from` an absolute path in the guest holding one public key of that [type](#ssh-key-types) (`ed25519` if left out; any other key fails the refresh); `to` a file name in `secrets.dir` ending `-active.pub`. After the new slot is healthy its key is copied there; if it changed, the site config's `hooks.after_readback` command runs ([config.md](config.md#hooks)). Needs `handoverCheck` |
| `handoverCheck.command` | with `readBack` | A shell command run in the new slot every 20 s, for up to 15 minutes, after the keys are read back. The old slot is stopped only once it passes; if it never does, the old keys are put back, the new slot is stopped and the refresh is held. Not run when no slot was running before. Required with `readBack` and refused without it |
| `ha` | no | `true` or `false` (default). An HA resource for the guest, requested state `started`. Needs `replicate: true` |
| `replicate` | no | `true` or `false` (default). A replication job to every other online node, on the site config's `refresh.replicate_schedule` |
| `haRule` | no | `same-identity` or `two-slots`, with `ha: true`. The name of an HA rule (`[A-Za-z][A-Za-z0-9_-]{0,63}`) made by hand in Proxmox; pvebakery adds the guest's HA resource to it (for two-slots, the active slot) and takes it out on retire (a two-slots slot that is the rule's only member stays named until the next slot joins, so Proxmox doesn't delete the rule; until then Proxmox refuses other guests joining it). A missing rule fails, except in a data volume's put-back |
| `replaces` | no | Same-identity VMs only. `vm:<vmid>` or `ct:<vmid>`, another guest's: this guest isn't started while that one runs or HA asks for it started (they share a MAC, say) |
| `githubRunner.app` | with `githubRunner` | Same-identity VMs only. A name: `/usr/local/lib/<app>/github-app.sh` on the node, a GitHub App helper the site writes and installs, answering `registration-token` and `status` |
| `githubRunner.register` | with `githubRunner` | An argv list run as root in the guest with a registration token on its stdin, after the launch command; the first item an absolute path; no spaces, quotes or `$`. The launch then waits up to a minute for GitHub to see the runner online. A refresh never stops a runner that is on a job |
| `refreshWindow` | no | `"HH:MM-HH:MM"`, start and end different, in the site config's `timezone` (else the node's local time). May wrap past midnight. Outside it the daily run leaves the guest alone; a refresh asked for by name ignores it. The daily runs are at 02:15 and 03:00 in the same zone, each starting up to 10 minutes late, so give it a window that has one of them: `check` warns about an enabled template whose window has neither, that delay included. Not with `onDemand`, which only a refresh by name changes |
| `idleCheck.command` | with `idleCheck` | A shell command run as root in the running guest (each running slot of a two-slots guest) just before a refresh would stop or swap it: exit 0 means idle and the refresh goes ahead. Anything else, a timeout or an agent error included, means busy: the guest is left alone and the next window (or run, without `refreshWindow`) asks again. It runs under the guest's own `timeout` (coreutils, where the guest has it), which kills one still running after 100 s, so a hung check isn't left behind in the guest; pvebakery stops waiting at 120 s whatever happens. A first launch, or a guest that isn't running, isn't asked. `pvebakery refresh --force <name>` skips it; a refresh by name without `--force` still asks |
| `idleCheck.maxSkips` | no | An integer from 1 to 365 (default 7): after this many windows with the guest busy since its refresh became due (runs under 12 hours apart count once; the count ends when it is refreshed or found up to date), a ⚠️ a day says the refresh is waiting. It is never forced |
| `secretRotation` | no | `auto`, `notify` or `manual`: what the scheduled run does when one of the guest's secrets changed: a `secrets.dir` file as much as a source's value. `auto` swaps it onto the same image (inside `refreshWindow`), `notify` posts a ⚠️ once a day, `manual` never checks. Default: `auto` for `two-slots`, `notify` for `same-identity` and for `two-slots` with a `dataVolume` (its handover stops the guest for a minute or two) ([config.md](config.md#secret-rotation)). Not with `onDemand`: the scheduled run never checks such a guest's secrets, and its next refresh by name applies a changed one |
| `onDemand` | no | Same-identity VMs only, not with `ha`. `true` or `false` (default). A guest kept off between uses, such as a test node: `pvebakery refresh <name>` (with or without `--force`) makes it, or swaps it onto a fresh root disk from its target image even when it already runs that image, stopped or running, and starts it and checks it as any swap does. The scheduled run and a build's refresh never make, swap, start or check it, whatever image it runs and whether it runs (except a swap cut off part-way, which the next run puts back and starts, as for any guest), and it is never started at boot (`onboot` off) nor held. Stopping it is the site's: shut it down when done ([below](#on-demand-guests)) |
| `enabled` | yes | `true` or `false`. A disabled template is skipped by the daily refresh unless named. Its `baked` check still runs at build time |

Changing `vmids`, `cores`, `memoryMiB`, `swapMiB`, `cpuUnits`, the network, `guestName` or a container's
`dataVolume.mountPoint` or `dataVolume.backup` doesn't reach a running guest
by itself: it is reported as drift, and a refresh asked for by name applies it with a swap onto the same image. The
exception is a container that differs in nothing but `cores`, `memoryMiB`, `swapMiB` or `cpuUnits`: a refresh by name
and the scheduled run both set those [while it runs](#a-containers-size). A refresh by name also applies a changed,
added or removed secret, including a new value in the file or the manager: it compares each with the fingerprint
recorded when the guest was given it, and swaps onto the same image if any differs
([config.md](config.md#secret-rotation)). The scheduled run checks secrets too, once a day, as `secretRotation` says.
`ha`, `replicate` and `files` are brought in line on every run.

A `rootDiskGiB` raised above a running guest's root disk is only warned about, at most once a day: a refresh by name
doesn't swap or resize a guest for it, and the next image's refresh makes the root disk at that size. A root disk bigger
than the template's isn't drift. Options set by hand on a container's `rootfs` line (`mountoptions`, `acl`, `quota`) stay
through its refreshes; its `size` is the largest of the recipe's, the template's and what it was. A failed or cut-off
refresh puts the old root filesystem back with the size its line had. Where that refresh ran under v0.16.0 or earlier,
the line can say the new one's size instead, until the next good refresh.

#### A same-identity VM's detached disks

A same-identity VM's swap leaves the root disk it replaced on the VM, detached (`unusedN`), as the rollback. Once the
new root passes its health check, the swap deletes the rollback before that one, after its journal is exported
(`hooks.export_journal`).

It deletes only detached disks the cluster state (`guests.json`) recorded: the last swap's rollback, and an older root
disk Proxmox wouldn't delete yet. Any other detached volume is never deleted: the data volume or a disk detached by
hand, a volume `qm rescan` added, or an old root disk the state lost track of. The refresh goes ahead, and its ✅ and the
journal name each such volume as left detached, at every swap until you attach or delete it by hand (root).

A swap that was cut off is the same. Its marker lists every volume the VM's config held before the swap, attached or
detached, and the next run deletes only a detached volume that isn't in that list: the cut-off swap's new disk.

- **Known limit:** a volume that first came into the VM's config between the cut-off and that next run, then left
  detached, can't be told from the new disk, and is deleted with it.
- A marker written by v0.16.0 or earlier has no such list. That next run then deletes no detached volume, and the
  journal names the ones to check by hand.

#### Expected secrets

A recipe version's `expectsSecrets` is a contract between two files: the recipe's author knows
what the software reads, the launch template's author supplies it. `check` fails a template that runs that version
and doesn't supply a name, naming both files:

```
launch-templates/app.yml: secrets: recipes/app/1.4.0.yml expects db-password in /etc/pvebakery/secrets/, which this template's secrets don't supply: add each, or name it in secretsSuppliedElsewhere if a launchHook, or the image's own code (from its data volume, say), puts it there
```

A `secrets` entry supplies the name it has in the guest: a file name, or the `as` of a `{from, as}` or
`{source, ref, as}` entry. The version compared is the one the guest runs: the `pin`'s, else the one the recipe's
pipeline builds (the newest image is that version's from its first build on). A pin to a version whose file has
since left the tree isn't compared. `secretsSuppliedElsewhere` is the opt-out for a name something other than
`secrets` puts there (a `launchHook`, or the image's own code copying it from its data volume):

```yaml
# recipes/app/1.4.0.yml
expectsSecrets: [db-password, app.env]
# launch-templates/app.yml
secrets: [app.env]
secretsSuppliedElsewhere: [db-password]   # the launchHook writes it
```

Where it can read this node's published manifests (on a node, as root), `check` also warns, never fails, about a
template that isn't pinned when its recipe's newest published image is of another version than the pipeline builds
(a new version not built yet) and that image's recorded `expectsSecrets` names a secret the template neither supplies
nor names in `secretsSuppliedElsewhere`: the guest runs that image until the next build, so a refresh before then
may fail (if its software reads that secret). Supply it in `secrets` until the build, or let the build end the
warning. A guest still on an image older than the newest isn't compared.

### CPU weight

`cpuUnits` decides who gets the CPU when guests want more than the node has: one at 50 gets about half the time of one
at 100. While there's CPU to spare it changes nothing, so a guest that runs long, all-core work can have every core of
an idle node and still give way on a busy one. Give that guest a low value rather than every other guest a high one.

Proxmox keeps a node's VMs in one cgroup and its containers in another, and the kernel weighs guests only within each:
a VM's `cpuUnits` counts against the other VMs, a container's against the other containers. Between the two groups, all
the VMs together and all the containers together get an equal share, whatever their guests' values.

Taken out of the template, a guest keeps the value it has until it's made again (a `two-slots` refresh makes a new
guest; a same-identity one keeps its configuration). Set `cpuUnits: 100` to put Proxmox's default back.

### A container's size

`pvebakery refresh <name>` of a container on its target image that differs from its launch template only in `cores`,
`memoryMiB`, `swapMiB` or `cpuUnits` sets them on the running container: no stop, the same root filesystem. Any other
difference, a changed secret (or one with no fingerprint recorded) or a new image swaps it as usual and applies the size
with it. A VM's size always goes in with a swap. A secret, or the fingerprint key, that can't be read fails the refresh,
since nothing then says whether one changed.

**The scheduled run does the same by itself**, inside the container's `refreshWindow` (at any scheduled run without
one), with the same checks and put-back, and posts a ✅ with what it applied. So the launch template always wins: a size
changed by hand (`pct set --memory` in an emergency, say) goes back to the template's at the next window. Change the
template to keep it.

- **Swaps come first.** With a new image due, or a secret that `secretRotation: auto` rotates in that run, the swap
  applies the size, with no resize before it. A changed secret that only gets a ⚠️ (`notify`) doesn't hold the size up:
  the container keeps the secrets it has. Nor does a rotation that waits for an idle guest. A new image's swap that is
  held, or waits for an idle guest, does: the size waits with it, and a ⚠️ a day says so. A rotation whose swap fails
  leaves the size unset too: a ⚠️ says so, and a scheduled run with no rotation to try sets it.
- **A resize that failed after the sizes were set isn't tried again**, whether a refresh by name or the scheduled run
  made it, until the launch template, its hook script or the image changes, or `pvebakery refresh <name>` applies it.
  A template that goes back to the old sizes ends it too, so the new ones can be tried again later. The guest's other
  upkeep goes on, and a ⚠️ a day reports the drift and the failure.
- **Where nothing was changed** (it uses more than the new limit, or a backup holds its lock) the next scheduled run
  tries again, with a ⚠️ a day, not a ❌.
- **Left alone:** a disabled template and a stopped container. A template pinned to an image has its size applied like
  any other. A build's refresh of its own recipe's guests, and any other difference, only report the drift.
- **`swapMiB` or `cpuUnits` taken out of the template** leaves the container's as it is, with no drift, as does a
  refresh by name. `cores` and `memoryMiB` can't be left out.

In both cases:

- **Refused** when the container uses more memory or swap than the new limit, with both numbers and nothing changed: a
  memory limit below what's in use gets processes killed, and the kernel doesn't take back swap already in use. Memory
  in use leaves out the page cache, which the kernel can drop, but counts tmpfs files. Free some, or stop the
  container's busiest service, and run it again. Within the last 1% or so of a limit Proxmox slows the container down
  (`memory.high`), so leave it room.
- **Checked** in the container's cgroup on its node, not only in its config, for up to a minute: Proxmox sets memory,
  swap and the CPU weight at once, and `cores` at `pvestatd`'s next pass, about 10 seconds later. Then the template's
  health check runs.
- **Put back** if a value isn't in effect, the health check fails or the run is stopped: the old values are set and read
  back, and the ❌ says so. If that fails too, or the container has come to use more than the old limit, the ❌ says it
  may still have the new sizes. A set that Proxmox itself broke off half-way is the one case pvebakery doesn't put back:
  the config still has the old values, and Proxmox ignores a value the config already has. The ❌, and a ⚠️ a day until
  it's right, then name the limits that are off and the `pct set` commands that put them back (one that sets another
  value, one that sets the old one); `pvebakery refresh <name>` applies the new sizes instead. After a put-back that
  failed, the config may match the template, with no drift to report, and so may that of a run killed outright (a node
  reboot) before its health check. So each resize is recorded in the cluster state before it sets anything (no record,
  no resize), and the next run that finds one unfinished checks the limits and the health check again: a ⚠️ a day, with
  the old sizes, until they pass. After any other failure the drift is reported until a refresh succeeds.
- It isn't asked its `idleCheck`, since nothing is interrupted. A stopped container is left alone, one HA has moved is
  changed on the node it's on, and the library lock keeps it apart from other jobs that change guests, as for any
  refresh.
- A swap onto the same image happens only for another difference or a changed secret, as before: `--force` skips the
  `idleCheck` and nothing else.

### SSH key types

What `hostKey[].type`, `readBack[].type`, a warm pool's `hostKeyType` and `authorizedKey.type` take:

| Type | The key's algorithm | OpenSSH |
|---|---|---|
| `ed25519` | `ssh-ed25519`, the default | any |
| `ecdsa-p384` | `ecdsa-sha2-nistp384` | any |
| `mldsa44-ed25519` | `ssh-mldsa44-ed25519`, post-quantum hybrid | 10.6 or later |
| `mldsa87-p384` | `ssh-mldsa87-p384`, post-quantum hybrid | 10.7 or later |

**`check` can't tell which OpenSSH a guest has, so the build and the refresh do.** For a `hostKey` or `hostKeyType`
other than `ed25519`, the build's test stage (for a template with a `healthCheck.baked`) makes a throwaway key of the
type in the test instance, and checks that OpenSSH there reads it and that sshd's config (`sshd -T`) has its file and
its algorithm. A launch or refresh checks the real guest the same way. A container's refresh that fails it gets the old
root filesystem back and is held; a container's first launch is left stopped, as after any failure. A warm pool has
already taken a worker out by then, and tries again at every run, so give its template a `healthCheck.baked`.
Debian 13's OpenSSH is 10.0, so it has neither ML-DSA type. The clients need the type as well.

**A container's host key is made and read by `ssh-keygen` on the node that runs the refresh, so that node's OpenSSH
has to have the type too.** This comes first: when it fails (the node lacks the type, or a key file is damaged or
doesn't match its `.pub`), no container is made and a running one isn't touched. It isn't held: each run tries again
and alerts, so it goes through once the node's OpenSSH or the file is put right.

### Rotating a container's host key

A container keeps its host key until its launch template says otherwise: nothing moves an `ed25519` one by itself. To
change it with no changed-key warning, offer both for a while:

1. Name both, the one it has first, and the new one by a name of its own (the old name with a new `type` is refused at
   the next swap, before anything is changed):
   ```yaml
   hostKey:
     - {name: web-ssh-host-ed25519, type: ed25519}
     - {name: web-ssh-host-p384, type: ecdsa-p384}
   ```
   The new one is made at the container's next swap, a new image's for example. `hostKey` alone isn't reported as drift
   and `pvebakery refresh <name>` doesn't swap for it.
2. Once it has been swapped, give clients the new key, from `web-ssh-host-p384.pub` in `secrets.dir`. An OpenSSH client
   that has the old key goes on using it, and with `UpdateHostKeys` adds the new one by itself.
3. When every client has it, name only the new one: `hostKey: [{name: web-ssh-host-p384, type: ecdsa-p384}]`. From the
   next swap a client that has only the old key gets the warning. The old key's files stay in `secrets.dir`: delete them.

A health check that names a key's file (`/etc/ssh/ssh_host_ed25519_key`) changes with step 3; the new types' files are
`ssh_host_ecdsa_key`, `ssh_host_mldsa44_ed25519_key` and `ssh_host_mldsa87_p384_key`.

### On demand guests

A same-identity VM with `onDemand: true` runs only between a refresh by name and its shutdown: a test node that
should be off between tests and fresh at the start of each. [pve-nested.yml](../examples/pve-nested/launch-templates/pve-nested.yml)
is one.

- **`pvebakery refresh <name>`** makes it (the first time), or swaps it onto a fresh root disk from its target image
  (a new image's, if one has arrived since) and starts it, whether it was stopped or running and whether or not its
  template drifted: everything done on its root disk since is gone (a `dataVolume`, if it has one, stays). The swap is a same-identity swap like any other: the template's
  fields and secrets applied, the old disk kept for rollback, put back (and started) if the new one fails its health
  check. Its `idleCheck`, if any, is asked only when it's running, as for any guest; `--force` skips it.
- **The scheduled run and a build's refresh leave it alone**, with a log line: not made, swapped, started or brought in
  line (no up-to-date pass, no secret rotation), even when a new image has arrived. A running one is in use, so it
  isn't swapped under whoever uses it; the next refresh by name takes the new image. A swap cut off part-way (a node
  reboot) is still put back by the next run, as for any guest.
- **Never started at boot**: `onboot` is off (an existing guest's goes off at its next refresh by name), and it can't
  be in HA, whose requested state `started` would start it again. A failed swap is never held: only a refresh by name
  swaps it, and that ignores holds.
- **Stopping it is yours**: `qm shutdown <vmid>` on its node, or whatever your site uses. pvebakery has no stop
  command.

### A two-slots data volume

A `two-slots` template with a `dataVolume` keeps one volume (the VM's `scsi1`) for good and hands it to each new slot,
so the new image boots and is checked before the old one stops, as same-identity can't, and the state survives, as
plain two-slots can't. A refresh:

1. Makes the new slot on the node the volume is on (beside the old slot, so the image must be cached there too; that
   copy is checked before the idle slot's rollback copy is destroyed, so an image not there yet costs nothing) from
   its image alone, and starts it: secrets and files go in, then `healthCheck.baked` must pass. No launch command
   yet, and not in HA or replicated. A failure destroys it, the old slot untouched (held, as any failed health check,
   unless the old slot was already stopped).
   With an `idleCheck`, the old slot is then asked again (minutes have passed since the refresh first asked): busy
   now, the new slot is stopped and kept for a look, the old one keeps running with the volume, and the next window
   tries again, as for a guest found busy at first; but the idle slot's rollback copy is already gone by then, and
   each busy window makes and boots a new slot again. What's left of the gap is the key's handover (with `readBack`,
   up to 15 minutes) and step 2 (up to 5 minutes): seconds when neither waits.
2. Drops the old slot's replication jobs before stopping it and waits for them to be gone (they name its volume). One
   that can't be removed in 5 minutes (a replication target offline) stops the refresh here: the old slot is as before,
   the new one is stopped (held, unless the old slot was already stopped), nothing went down; the old slot's replication
   to that target comes back once the job's removal has finished: each run that reaches the template (enabled, inside
   its `refreshWindow`) makes the missing job again, held or not.
3. Writes a `handover` marker into the guest's row in `guests.json` (not writable: nothing stopped, the refresh fails).
4. Retires the old slot (out of HA, not started at boot, shut down), then shuts the new slot down too. If the old slot
   is its `haRule`'s only member, the rule is kept, still naming it, until the new slot takes its place in step 6
   (Proxmox would otherwise delete the emptied rule). Until then Proxmox refuses any other guest joining that rule, as
   it names one that isn't in HA.
5. Moves the volume: `move_disk` with `target-vmid` (`qm disk move <old> scsi1 --target-vmid <new> --target-disk
   scsi1`), on the same node and storage. Proxmox renames it to the new VMID's.
6. Starts the new slot with it: the volume mounted, the launch command, then the whole health check (`baked` and
   `command`). Then it becomes active: started at boot, in HA, and replicated, which sends the volume in full once to
   each other node. The old slot stays stopped, with its root disk and no volume, for rollback until the next refresh.

The guest is down from step 4 to step 6: the old slot's shutdown, the new slot's (it booted for its baked check), the
move and the new slot's boot and health check. The reassign itself took 1.2 seconds by hand (measured below); in a
refresh the move step can take up to about 5 seconds more, as pvebakery checks a task Proxmox hands back every 5
seconds (`TASK_POLL`). So the guest's two shutdowns and its boot and health check set the downtime. The bounds are
the shutdown (up to 5 minutes), the move, and the boot and health check's tries; a failure then adds a put-back,
another boot and check.
The new slot boots twice without the volume mounted: for the baked check, and after the move (its fstab line is
written then, by the mount after boot), so `RequiresMountsFor=` alone doesn't hold a service back. A service that uses
the volume starts from the launch command, which runs once it's mounted, or has `ConditionPathIsMountPoint=` the mount
point so a boot without it skips it.

If HA moved either slot to another node while the new one was made, the refresh stops before step 2: nothing is
stopped but the new slot, the old one runs on with its volume, and the ❌ isn't held, since the next refresh makes the
new slot beside the volume.

A failure from step 4 on puts the volume back: wherever it is now (read from both configs), it ends on the old slot,
which starts, passes its whole check and becomes active again; the new slot stays stopped for a look, and the refresh
is held (step `handover`). A `haRule` the old slot can't join again is only a log line: the guest runs without it, and
later runs try again. An old slot found still running is given its launch command again only if the marker
says a put-back started it and doesn't say its launch command ran since (the marker records both as they happen): one
never stopped, or started again by HA or at boot before the handover took it out, isn't, as any guest HA restarts.
If the volume is on neither slot or both, or can't be moved back, neither slot is started (the volume is never in use
twice), the marker stays and the ❌ says to look by hand. A run cut off mid-handover
(SIGKILL, a node reboot), or one that finished but couldn't write `guests.json`, leaves the marker, and the next
run, whatever the window or `enabled` say, settles it first. If the new slot holds the volume and runs, and the
marker doesn't say it already failed, it's checked there in full (the volume mounted, the launch command if the
marker says a run started the slot and the command hasn't run since, the whole health check): passing, it's kept and recorded as
the active slot, the handover done (a ✅). Otherwise the volume goes back the same way, and the refresh after that tries
again. A put-back that systemd stops is given the units' stop limit (`TimeoutStopSec`, sized for the longest put-back)
to finish: the stop waits until the volume is back, then ends the run; a SIGKILL anyway (a node reboot)
inside the move itself can leave the volume renamed but in neither config. Then (root): `pvesm list <storage>` shows
it as `vm-<vmid>-disk-N`, named for one slot; `qm rescan --vmid <vmid>` adds it to that slot as `unusedN`, and `qm set
<vmid> --scsi1 <volume>` attaches it to that same slot, the one its name names; the next run's resume then keeps it
there or moves it back to the old slot. To put it on the other slot yourself, reassign it (`qm disk move <vmid>
<disk> --target-vmid <other> --target-disk scsi1`), which renames it to its new owner. **Never `qm set` a volume onto
a VMID its name doesn't name:** Proxmox deletes every disk named for a VM with that VM, so a later destroy of that
slot (a refresh destroys the idle slot) would take the guest's data. Unsure: stop, and destroy neither slot.
Throughout, the slot holding the volume is the active one, running or not, and is never destroyed; both slots holding
one is refused, touching neither, and so is neither
holding one while a slot holds an `unusedN` (the guest's data may be that one, so no new, blank volume is made). Nor
is a slot destroyed that holds any other volume besides its root disk (`scsi0`) and cloud-init drive (`ide2`), on any
bus (`scsiN`, `virtioN`, `sataN`, `ideN`, `efidisk0`, `tpmstate0`) or as `unusedN` (one a reassign cut off left
behind, or a disk added by hand; a CD-ROM isn't counted), on any two-slots template, with a `dataVolume` or not: the
refresh fails naming it, before anything changed, and says what to do for its case (the template has no
`dataVolume`; the other slot already holds the guest's volume; neither does), with the same rule: reassign with `qm
disk move`, never `qm set` onto a VMID the volume isn't named for. The refusal holds the template, so once it's
settled, `pvebakery refresh <name>` tries again.

**A volume the config doesn't name.** Proxmox deletes every volume named for a VM (`vm-<vmid>-…`) with it, on every
storage of its node that holds guests' disks, in its config or not. So before pvebakery destroys a slot, a warm pool's
worker or an older template VM, it lists those volumes, and refuses while there is one that neither the guest's config
nor a snapshot's names: a disk detached and forgotten, say, or one restored by hand. The ❌ names the volume and changes
nothing. To keep it, as root on that node: `qm set <other> --scsiN <storage>:0,import-from=<volume>` copies it to
another VM. Then, or if nothing needs it, `pvesm free <volume>`. Don't use `qm disk rescan` for this: it adds the volume
to the guest's own config as `unusedN`, and the next refresh then deletes a worker or an older template with it. This
refusal isn't held: the next refresh looks again. Replicas on other nodes don't count. A storage that isn't active can't
be looked at: that's only a log line, and the destroy goes on.

A new guest whose creation fails is normally removed. With such a volume there it's stopped and kept instead. For a
same-identity VM, and for a slot that was given a new, blank `dataVolume` (the template's first slot, or the first since
it got a `dataVolume`), always destroy the half-made one by hand too, after copying or freeing the volume (the ❌ has
the command). pvebakery records the kept VM, or one whose removal failed, in `guests.json` (`half_made`: its VMID and
when Proxmox made it) and no refresh takes it as the guest, or as the active slot, until it's destroyed, even once the
volume is gone or in its config after a rescan, or if you start it. After that the next refresh makes it again. A VM
made or restored under that VMID since was made at another time, so it isn't taken for the half-made one. If the kept
VM holds the guest's data (you moved it there by hand), never destroy it: the ❌ says what to do instead. A half-made
slot without a data volume needs none of this: the next refresh makes it again itself once the volume is gone. If the
time couldn't be read when the VM was recorded (`null`), any VM there counts as the half-made one, and every refresh
refuses it, with a data volume or not, and never destroys it: the ❌ says how to settle it.

If `guests.json` couldn't be written then (no quorum), the ❌ says so, and only what's there can tell: a refresh refuses
a same-identity VM that `guests.json` doesn't record while a volume its config doesn't name is there, and a stopped slot
that holds the data volume but isn't the recorded active slot while such a volume is there or the recorded one runs.
A half-made container isn't recorded: one is left alone until it's started or destroyed by hand.

**If the old slot won't start because its volume "does not exist".** Proxmox failed after it had renamed the volume and
before it wrote either config: the old slot's `scsi1` still has the old name, and the volume is now named for the new
slot. Neither slot runs, and each refresh fails the same way until it's put right. Check with `pvesm list <storage>`
that a `vm-<new vmid>-disk-N` is there that neither config names, and destroy neither slot: destroying the new one
deletes the data. Then, as root on their node:

```sh
qm rescan --vmid NEW                    # adds the volume to the new slot as unused0
qm set OLD --delete scsi1               # the old slot's line, which names a volume that's gone
qm set NEW --scsi1 STORAGE:vm-NEW-disk-N
pvebakery refresh NAME                  # back to the old slot, which starts; exits 1: the new image isn't in yet
pvebakery refresh NAME                  # tries the image again
```

In between, the old slot lists the missing volume as `unused0`. Leave that line: Proxmox drops it when the volume comes
back under its old name, and deleting it by hand after that would delete the data. If the volume comes back under
another disk number, the line stays, and a later refresh refuses that slot because of it. Remove it only once `qm
config OLD` shows the data as `scsi1` under a different name from `unused0`'s and `pvesm list STORAGE` shows no volume
of `unused0`'s name, since removing the line deletes a volume of that name: `qm set OLD --delete unused0` (not tried on
a real node).

A reassign that fails one step later leaves the volume in neither config, and the ❌ says how to find it. Both were
tried on Proxmox VE 9.3.1 (2026-12-23) by making the reassign fail at each point; the data came through.

A first launch, or a template that gains `dataVolume` while a slot without one runs, gives the new slot a new, blank
volume, as same-identity's first launch does.

To roll back, don't start the stopped old slot by hand: it has no volume, no HA, no replication and onboot 0, and
guests.json still names the other slot. Set the template's `pin` to the previous image and run `pvebakery refresh
<name>`: the free slot is made again from that image and the volume is handed over to it, as at any refresh. Taking `dataVolume` out of a template
leaves the volume on its slot: the next refresh refuses to destroy that slot once it's the idle one (held), until the
volume is moved or deleted by hand.

What's tested on the stub cluster (`tests/test_two_slots_data.py`): the handover, a failed check after the move and
its put-back, an old slot that fails its check in the put-back too, a stop (SIGTERM) mid-handover, as a put-back begins,
as a resumed one does and as a handover is given up before anything stopped, a move that fails,
a volume found on neither slot (neither started), an old slot that won't start, a run cut off mid-handover and resumed
(with and without the old slot's launch command run), a handover that finished but wasn't recorded (kept), a `haRule`
with the slot as its only member (kept through a handover, a put-back and a resumed one), the old slot busy when asked
again,
the first launch with a blank volume, both slots holding a volume, and a half-made slot kept with a blank one (refused,
first or beside a running slot, and once the volume it was kept for is gone). What the stub can't show, `move_disk` with
`target-vmid` on a real node, was checked by hand on Proxmox VE 9.3.1 (2026-12-17), on a ZFS pool storage, with two
throwaway VMs without an OS on one node: the old one with a root disk and a 1 GiB `scsi1` holding a marker, replicated
every minute to two other nodes; the new one with a root disk, replicated to one of them. In the refresh's order, but
for the new VM's job:

- Removing the old VM's two jobs while it ran took about 35 seconds to finish (`pvesr delete`, then the jobs gone
  from `/cluster/replication`); each removal deleted the job's replicated volumes, both disks, on its target node
  (`delete stale volume` in `/var/log/pve/replicate/<job>`) and its replication snapshots on the source.
- `qm stop` on both, `qm disk move <old> scsi1 --target-vmid <new> --target-disk scsi1` and `qm start <new>` took
  4.5 seconds in all; the move itself 1.2 seconds (a reassign: the volume renamed to the new VMID's, `scsi1` gone
  from the old VM's config, no `unusedN` left behind). The marker read back intact from the renamed volume.
- The new VM's job, made before the move (a refresh makes it after, at activation), picked the moved volume up at
  its next run: sent in full, then incrementally, with no error and no change to the job. A job made after the move
  sends every volume in full at its first run, as for any new job, so the refresh's order is the simpler case.
  Removing that job deleted both its volumes on the target.

A refresh adds the two slots' shutdowns, the new slot's boot and health check, and up to 5 seconds' polling of the
move. Whole refreshes first ran on Proxmox VE 9.3.1 on 2026-12-23, on a nested single node with a 1 GiB volume: the
guest was down for 35 to 39 seconds each time, and a marker file came through. Up to v0.11.1 every such handover was
taken as failed, though the volume had moved: the move's task ID holds a `>`, which pvebakery's pattern stopped at. A
reassign made to fail before its rename was put back on the old slot, and the next refresh handed the volume over.

### Backups of a data volume

A container's data volume is left out of Proxmox VE's backups unless its launch template says otherwise: pvebakery makes
it with `backup=0`, so a backup job succeeds but saves only the root filesystem, which the next refresh replaces anyway.
If the volume holds something that can't be made again, such as a database, include it:

```yaml
dataVolume:
  sizeGiB: 20
  mountPoint: /var/lib/app
  backup: true
```

- **It only marks the volume.** pvebakery makes no backup job: that's yours, in Proxmox VE (Datacenter → Backup).
- **An existing container** gets a changed setting as it gets any other drift: reported once a day, and applied by a
  refresh asked for by name or by the next image's. That is a swap, so the container stops for about a minute. Only
  `backup=` changes on its `mp1` line; the volume and its other options stay. If Proxmox VE refuses the change (a backup
  holds the container's lock, say), the refresh fails and the container runs on as it was.
- **Left out of the template,** a new container's volume gets `backup=0`, and an existing one's setting stays as it is,
  with no drift: one set by hand, or one from a `backup: true` since taken out. To turn it off, set `backup: false`.
- **A VM's data volume** is in the VM's backups already, as any disk of its is, so `check` refuses `backup` there.

### warm-pool

N disposable VM workers. Each is made from the image (not started at boot), started, checked to be on its row's
address, given its files and the dispatcher's key, health-checked, shut down cleanly, snapshotted `clean` and started
again. Workers are replaced one at a time, so the pool never empties.

**Each worker needs a DHCP reservation** of its row's `mac` to its `address`, which the dispatcher dials. A new worker
whose guest agent doesn't report that address within 2 minutes fails the refresh: it's removed, never listed in the pool
file, and the alert names the MAC and address to check. A worker already made isn't checked again until it's replaced.

**The dispatcher is the site's software**, running in the guests of another launch template. pvebakery only writes a
worker list into it and waits for it to let a worker go. Handing out jobs, rolling a worker back to `clean` after each
one, and reporting which workers it holds are the dispatcher's job. [examples/warm-pool](../examples/warm-pool/) has a
small one to start from. The contract:

- pvebakery writes `pool.file` in the dispatcher's active slot: JSON
  `{"workers": [{"vmid", "address", "hostKey"}, …]}`, the workers ready to use. The dispatcher should re-read it.
- The dispatcher writes `pool.state`, rewritten on every pass after it re-reads the pool file: JSON with a `workers`
  object keyed by the VMIDs it still holds. Before replacing a worker, pvebakery takes it out of the pool file and waits
  until `pool.state` is newer and no longer lists it, for up to an hour; a missing or stale state file counts as held.
- The dispatcher's public key (`authorizedKey.from`) is installed in each worker, limited to the dispatcher's
  addresses.
- The `acl` entry gives the dispatcher's Proxmox user its role on each worker (for the rollback); Proxmox drops it when
  a worker is destroyed, so pvebakery puts it back.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name |
| `description` | no | Free text |
| `recipe` | yes | A `vm` recipe a pipeline builds |
| `refresh` | yes | `warm-pool` |
| `dispatcher` | yes | The name of a `two-slots` launch template of the same recipe. Its active slot is the dispatcher |
| `workers` | yes | A non-empty list, one row per worker |
| `workers[].vmid` | yes | 100 to 999999999, used by no other launch template, in no `vmidRange` |
| `workers[].node` | yes | The worker's node |
| `workers[].mac` | yes | Upper-case `XX:XX:XX:XX:XX:XX`, one per worker |
| `workers[].address` | yes | `a.b.c.d`, one per worker: the address the worker's DHCP reservation gives it (pvebakery doesn't make the reservation, but checks that a new worker gets it) |
| `cores` | yes | An integer ≥ 1 |
| `memoryMiB` | yes | An integer ≥ 256 |
| `cpuUnits` | no | As for two-slots. Like `cores`, a change reaches a worker when it is next made |
| `rootDiskGiB` | no | As for two-slots |
| `network.bridge` | yes | The NIC's bridge or SDN vnet, by name (letters, digits, `_ . -`) |
| `network.vlan` | yes | `null` or 1 to 4094 |
| `network.address` | yes | `dhcp` |
| `authorizedKey.from` | yes | An absolute path in the dispatcher: its public key |
| `authorizedKey.type` | no | That key's [type](#ssh-key-types), `ed25519` if left out; any other key fails the refresh |
| `authorizedKey.to` | yes | An absolute path in each worker: written as `restrict,from="<fromAddresses>" <key> <dispatcher>` |
| `authorizedKey.fromAddresses` | yes | A non-empty list of `a.b.c.d`: the dispatcher slots' addresses |
| `pool.file` | yes | An absolute path in the dispatcher: the worker list pvebakery writes |
| `pool.state` | yes | An absolute path in the dispatcher: what the dispatcher holds now, which it writes |
| `acl.user` | yes | `user@realm` |
| `acl.role` | yes | A Proxmox role name. Set on `/vms/<vmid>` for each worker, not propagated |
| `files` | no | As for two-slots |
| `launchCommand` | no | As for two-slots |
| `healthCheck` | yes | As for two-slots |
| `pin` | no | An image file of this recipe ending `.qcow2` |
| `guestName` | no | As for two-slots |
| `hostKeyType` | no | The [type](#ssh-key-types) of the worker host key the pool file lists. Left out, or `ed25519`: the one its first boot made. Any other: pvebakery makes one in each worker before its `clean` snapshot, and the refresh fails if the worker's sshd wouldn't offer it. The worker's sshd still offers its other host keys; only this one is in the list. Changing it makes the workers again, one at a time |
| `enabled` | yes | `true` or `false` |

A warm pool takes no `vmids`, `node`, `secrets`, `dataVolume`, `ha`, `replicate` or `refreshWindow`. Warm pools are
refreshed after every other launch template.

### template

Per node, two VMIDs used in turn. When a new image arrives, each node gets a Proxmox template VM made from it in the
VMID not in use; it is never started. The older template is destroyed once no linked clone uses it. Whatever makes the
linked clones (a CI runner manager, say) is the site's software. A template VM is tagged `naming.tags.template` and
`<name>` (not `lt-<name>`), and pvebakery's state names each node's current one (`nodes.<node>.active` in
`guests.json`). If that names none that's there (the row was lost), the next refresh takes the pair's template made from
the target image, else from the highest version, as the current one and records it, so the one being cloned isn't the one
destroyed to make room.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | As the file name |
| `description` | no | Free text |
| `recipe` | yes | A `vm` recipe a pipeline builds |
| `refresh` | yes | `template` |
| `templates` | yes | A non-empty list, one row per node |
| `templates[].node` | yes | A node name, once each. A linked clone needs its template on its own node |
| `templates[].vmids` | yes | Two different VMIDs, 100 to 999999999, used by no other launch template, in no `vmidRange` |
| `cores` | yes | An integer ≥ 1 (the clones' starting size) |
| `memoryMiB` | yes | An integer ≥ 256 |
| `cpuUnits` | no | As for two-slots: a linked clone starts with its template's. Like `cores`, a change reaches a template VM when it is next made |
| `rootDiskGiB` | no | As for two-slots |
| `network.bridge` | yes | The NIC's bridge or SDN vnet, by name (letters, digits, `_ . -`) |
| `network.vlan` | yes | `null` or 1 to 4094 |
| `network.address` | yes | `dhcp` |
| `pin` | no | An image file of this recipe ending `.qcow2` |
| `guestName` | no | As for two-slots |
| `enabled` | yes | `true` or `false` |

A template takes no MAC, secrets, files, health check, HA, replication or refresh window: nothing that only a running
guest uses.

## Launch hooks

`launch-hooks/<name>.sh`. A script a same-identity container's `launchHook` names, for what only the cluster may hold
(an API token, a node key) and no image may. It runs as root on the container's node, as `bash` with the VMID as `$1`,
after every first start of a root filesystem (a launch, a refresh, a put-back) and before the launch command and the
health check. Its output is logged, so it must print no secret. It has 300 s; a non-zero exit fails the launch or
refresh. A change to the script ends a hold. `check` only checks that a named hook's file exists. What a hook, or a
`launchCommand`, writes `check` can't know in advance: under `guest.config_dir`, the baseline skips only
`<config_dir>/*`, `<config_dir>/secrets/*` and the recipe's `baselineSkip`, and never anything named like a directory
of code: what it writes there named like code is reported by every audit, and code anywhere a skip matches goes
unaudited. A hook pushes data; code belongs in the image
([baselineSkip](#recipes)). See
[tests/fixtures/tree/launch-hooks/hello-hook.sh](../tests/fixtures/tree/launch-hooks/hello-hook.sh), and for a real
one, [examples/labgate-gateway](../examples/labgate-gateway/), whose hook imports device keys from a secret source.

## Cross-references `check` enforces

- A file's `name` matches its file or directory name; a recipe's `version` matches its file name.
- A component directory `<x.y.z>/` has its `<x.y.z>.yml`.
- A recipe's components and versions exist; every parameter it sets is declared by the component, and every declared
  parameter without a default is set.
- A placeholder in a component's inputs names a declared parameter (one with a dot is refused).
- A `{resolve: …}` names a source in the site config's `sources`, and `field` is one that source type has.
- A recipe's `parent` matches its `kind`.
- A pipeline's recipe version, infrastructure and distribution exist; a recipe has at most one pipeline.
- A pipeline's build instance names fit in 63 characters.
- A launch template's recipe has a pipeline (enabled or not).
- `two-slots`, `warm-pool` and `template` launch templates use a `vm` recipe; a container's is `same-identity`.
- A warm pool's `dispatcher` is a `two-slots` launch template of the same recipe.
- Only a `template` launch template uses a recipe any version of which sets `agentPermissive: false`.
- No VMID is used by two launch templates (including warm-pool workers and template rows), and none is inside an
  infrastructure's `vmidRange`.
- No two containers share a `hostname`.
- A `pin` is an image of the template's own recipe, with the right extension for its kind.
- A `two-slots` or `same-identity` launch template supplies every name its recipe version's `expectsSecrets` lists
  (the pin's version, else the pipeline's), in `secrets` or `secretsSuppliedElsewhere`, and the latter names only
  names the version expects and `secrets` doesn't supply.
- A `launchHook` names a file in `launch-hooks/`.
- Strategy and kind rules: `dataVolume` with two-slots needs `healthCheck.baked` and no `readBack`; `mac` not with
  two-slots, `macs` two-slots only; two-slots needs `address: dhcp`; `readBack` two-slots VMs only, with `handoverCheck` exactly when `readBack` is set;
  `swapMiB`, `hostKey` and `dataVolume.backup` containers only, a list of `hostKey`s one or two of different names and types; every SSH key
  type is one of [the four](#ssh-key-types); `hostname` and `launchHook` same-identity containers only; `replaces` and
  `githubRunner` same-identity VMs only; `onDemand` same-identity VMs only, not with `ha`; `haRule` same-identity or
  two-slots, with `ha`; `ha` needs `replicate`.
- No file in the tree names the `local` storage or `/var/lib/vz`.
- Removed keys (`logDir`, `network.egress`, `nodes`, `storage`, `schedule.expression`, a recipe's `dataVolume`) are
  refused by name.
