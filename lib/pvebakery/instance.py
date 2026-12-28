"""pvebakery.instance: a build instance: a VM (Instance) or a container (Container) driven through the
guest agent or pct, the step scripts it runs, and the build instances' cleanup.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import time

from pvebakery import common, config, owner, pve


# ---- building and testing a VM image ----------------------------------------------------------------------
# The build and test instances' cloud-init user data (SNIPPET), written to the build node's storage before each VM
# build (pipeline.build): only the guest agent, which pvebakery drives them through. No keys or passwords: nobody
# logs in. The cloud image's default user (debian, ubuntu, almalinux, rocky: Rocky Linux's checked on its first real
# build, 2026-12-17; alpine) still exists (cloud-init makes it, locked, with no credentials); launch templates add
# whatever access a guest gets. The build instance becomes the image, so what
# cloud-init sets here stays in it: `ssh_pwauth: false` leaves sshd's PasswordAuthentication no in every VM image.
# One file for every parent (a node's builds share it), so what only an EL parent needs is a no-op elsewhere
# (EL_AGENT): its agent package ships an allow-list (FILTER_RPC_ARGS in /etc/sysconfig/qemu-ga) without guest-exec,
# which pvebakery drives everything through, so the list is emptied (all of the agent's commands, as Debian's and
# Ubuntu's agents have them); and with SELinux enforcing, what the agent runs stays in the agent's own domain
# (virt_qemu_ga_t), confined to far less than a build's steps do, so that one domain is made permissive (a policy
# module, CIL's typepermissive; the rest of the system stays enforcing), where semodule is there. Both stay in the
# image (unless the recipe sets agentPermissive: false, AGENT_CONFINED): a launch and a refresh drive the guest
# through the same agent. Only while the list isn't empty yet (once, in a build instance: never in a guest, nor in a
# test instance but one of an agentPermissive: false image, never on Debian or Ubuntu), and then the agent is restarted
# to read it: at boot (bootcmd, before the package installs, for an image that ships the agent) and again before the
# agent is started (runcmd, for one the packages just installed). The module is loaded before the list is emptied,
# so a failed load leaves the list as it was: it's reported (logger -s: the journal, and cloud-init's output) and the
# script fails, and the runcmd copy or the next boot tries again; the agent keeps refusing guest-exec meanwhile, so
# the build fails at wait_agent (its message points at the console) rather than running steps the agent's confined
# domain would refuse. With no semodule at all (no SELinux tooling), the list is still lifted. The package's list is
# kept in the file as a comment (`#pvebakery: FILTER_RPC_ARGS=...`) above the emptied one, so a recipe with
# agentPermissive: false can put it back at the seal (AGENT_CONFINED). The restart is
# queued (--no-block), not waited for: bootcmd runs early in boot, where waiting for a unit ordered after it could
# hang the boot. An agent restarted while it refuses guest-exec has nothing running to lose: a ping can answer before
# the restart, so Instance.wait_agent waits until guest-exec runs a command, and the first step's exec never meets it.
# A later restart would lose a step: EL's agent package restarts the agent when it's upgraded (qemu-kvm.spec's
# %systemd_postun_with_restart; on EL 10's systemd, at the end of the rpm transaction), which stops everything the
# agent was running with it (its unit's processes) and forgets their PIDs. cloud-init's package stage (package_update,
# packages) can upgrade it, so wait_agent also waits for cloud-init to finish (CLOUD_INIT_DONE); and the build's own
# upgrade holds that restart (UPGRADE_DNF).
EL_AGENT = (
    "if grep -q '^FILTER_RPC_ARGS=.' /etc/sysconfig/qemu-ga 2>/dev/null; then"
    " if command -v semodule >/dev/null && ! { printf '(typepermissive virt_qemu_ga_t)\\\\n'"
    " > /run/permissive_qemu_ga.cil && semodule -i /run/permissive_qemu_ga.cil; }; then"
    " logger -s -t pvebakery 'semodule -i /run/permissive_qemu_ga.cil failed: qemu-ga allow-list left as it is,"
    " so guest-exec stays refused'; exit 1; fi;"
    " sed -i 's/^FILTER_RPC_ARGS=.*/#pvebakery: &\\\\nFILTER_RPC_ARGS=/' /etc/sysconfig/qemu-ga;"
    " systemctl --no-block restart qemu-guest-agent; fi")
# The agent enabled and started by the init system the image runs: systemd's (Debian, Ubuntu, AlmaLinux, Rocky Linux)
# or OpenRC's (Alpine, whose qemu-guest-agent-openrc subpackage, installed with the agent, holds its service of the
# same name; checked against aports 3.24-stable, 2026-12-17). An image with neither fails here and the build fails at
# wait_agent.
AGENT_ON = ("if command -v systemctl >/dev/null; then systemctl enable --now qemu-guest-agent;"
            " else rc-update add qemu-guest-agent default && rc-service qemu-guest-agent start; fi")
USER_DATA = f"""#cloud-config
# pvebakery's build and test instances: the guest agent only (pvebakery writes this file before each VM build)
package_update: true
packages:
  - qemu-guest-agent
bootcmd:
  - [sh, -c, "{EL_AGENT}"]
runcmd:
  - [sh, -c, "{EL_AGENT}"]
  - [sh, -c, "{AGENT_ON}"]
disable_root: true
ssh_pwauth: false
"""
SNIPPET = config.STORAGE + ":snippets/" + config.CFG["naming.snippet"]
SNIPPET_FILE = config.STORE + "/snippets/" + config.CFG["naming.snippet"]   # SNIPPET's path on a node
TAG = config.CFG["naming.tags.build"]    # every build and test instance carries it; nothing else is ever destroyed
DISK_STORAGE = config.CFG["storage.disk"]   # the instances' disks and cloud-init drives, on their node
AGENT_WAIT = 900                  # seconds for a new instance's guest agent and cloud-init (first boot installs it)
AGENT_PROBE_WAIT = 30             # seconds for each of wait_agent's probes through guest-exec to exit
# wait_agent's second probe, once guest-exec runs a command: cloud-init has finished, so nothing in its first boot
# (an upgrade of the agent's package: EL_AGENT's comment) restarts the agent under a build step. Bounded below
# AGENT_PROBE_WAIT, so a first boot still running is a probe that fails and is tried again, not one exec left hanging;
# any answer but timeout's 124 (done, or done with errors, as the first step's own wait takes it) is finished. With no
# cloud-init there's nothing to wait for. Run by sh, its script on stdin (input-data, as exec's).
CLOUD_INIT_DONE = """command -v cloud-init >/dev/null || exit 0
timeout 20 cloud-init status --wait >/dev/null 2>&1
[ $? -ne 124 ]
"""
EXEC_POLL = 2
# A guest agent refuses every command but a few ("Command guest-exec has been disabled") while the guest's filesystems
# are frozen: Proxmox's replication and backups freeze them for their snapshot, a second or so, every
# REPLICATE_SCHEDULE and at a new job's first run, which comes just after a refresh makes the job (a warm pool's
# first read of a new dispatcher slot meets it). A refused start (guest-exec) never ran, and a refused
# exec-status is only a read, so each API call is tried again for up to AGENT_FROZEN_WAIT seconds. `qm guest exec` is
# both in one process: only its refused start is tried again; a refused status poll there comes after the command
# started, so it fails and says the command may have run (a retry could run a registration twice).
AGENT_FROZEN_WAIT = 60
SHUTDOWN_TIMEOUT = 300
CREATE_LIMIT = 900   # seconds for a new guest's create, its disk's import or its image's extract included
CREATE_ABORT_WAIT = 60   # and then for its task to end, once told to: it kills its qemu-img or tar and frees the disk
IMPORT_LIMIT = 900   # seconds for a same-identity VM swap's import of its new root disk (launch.import_root)
# A same-identity put-back after a SIGTERM (restore_identity, then the runner): the import a stop waits for (its limit,
# and 30 s for its end: pve.pvesh_group), the shutdown and its wait, the start's agent wait, the registration and
# GitHub seeing it, and 5 minutes for the config calls. The TimeoutStopSec of every
# unit that runs a refresh or a build must be at least this, so systemd doesn't SIGKILL a put-back half done; a
# SIGKILL anyway (a node reboot) is resume_swap's, or a container's resume_ct. A two-slots data volume's put-back
# (twoslots.put_data_back) has its own bound, and the units' stop limit covers the longer of the two: the new slot's
# shutdown, its replica drop (guest.REPLICA_DROP_WAIT), the move (move_data's 600 s), the old slot's start and agent,
# the mount and the launch command (120 s each), the whole health check (guest.HEALTH_TRIES of 60 s + HEALTH_WAIT),
# and 300 s for the config calls, the start task itself and any agent-frozen retries (instance.AGENT_FROZEN_WAIT), with
# jobs.STOP_LIMIT's 2 minutes of rounding on top. A SIGKILL in it anyway leaves its marker, and the next run's
# resume_handover finishes it; one that lands inside the move itself can leave the volume in neither config
# (docs/tree.md says how to find it by hand).
SAME_PUT_BACK_WORST = (IMPORT_LIMIT + 30 + 2 * (SHUTDOWN_TIMEOUT + 60) + AGENT_WAIT
                       + 300 + 60 + 300)   # 300 + 60: the registration
DATA_PUT_BACK_WORST = (SHUTDOWN_TIMEOUT + 60) + 300 + 600 + AGENT_WAIT + 120 + 120 + 12 * (60 + 10) + 300
# A new guest's create that a stop waits for (create_guest), then the longer of two clean-ups, and 5 minutes for the
# config calls and listings, as above. A build's: two instances destroyed (destroy_ct's stop, unlock and destroy; a VM's
# has no unlock) and its staging emptied. A launch template's guest's (Guest.discard): its shutdown and the wait for it,
# its replica drop (guest.REPLICA_DROP_WAIT) and the delete task (pve.api_task's 600 s). One whose create was just
# stopped never ran and has no replicas, so that one takes only the delete; a container's failed launch is parked, which
# is only the shutdown.
CREATE_CLEAN_UP_WORST = (CREATE_LIMIT + CREATE_ABORT_WAIT + 30
                         + max(2 * (120 + 120 + 300) + 60, 2 * (SHUTDOWN_TIMEOUT + 60) + 300 + 600) + 300)
PUT_BACK_WORST = max(SAME_PUT_BACK_WORST, DATA_PUT_BACK_WORST, CREATE_CLEAN_UP_WORST)
UPGRADE_TIMEOUT = 1800
BOOTSTRAP_TIMEOUT = 1200  # s: a bootstrap's route wait (300), apk's lock wait (600), the install
READ_TIMEOUT = 120   # seconds for each read of exec_large's output, and its removal
# The reads are idempotent (`tail -c +N | head -c n`), so a read whose agent call fails (qga's "got timeout" under
# load, say) is tried again, READ_RETRIES more times; and all of one output's reads together get READ_DEADLINE, so a
# slow or hostile guest can't hold the runner for READ_TIMEOUT x every read (171 of them at the 64 MiB cap). A soft
# limit: each read's agent calls may still take their own few seconds (or AGENT_FROZEN_WAIT) past it.
READ_RETRIES = 2
READ_DEADLINE = 1800


class BuildFailed(Exception):
    def __init__(self, stage, step, detail):
        super().__init__(f"{stage}: {step}: {detail}")
        self.stage, self.step, self.detail = stage, step, detail
        self.recorded = False   # record_failure() sets it: the same inputs aren't built again (plan() says 'failed')
        self.published = None   # build() sets it on a stop after a good build: the published image's manifest
        self.record = True      # False: not a failure of the build's inputs, so build() doesn't record it
        self.size_held = None   # resize.resize_ct() sets it: a failed resize, True if the scheduled run won't retry it


class Superseded(BuildFailed):
    """Another run has built this pipeline, or was free to, while this one ran (its node was cut off, say): it publishes
    and records nothing."""

    def __init__(self, stage, step, detail):
        super().__init__(stage, step, detail)
        self.record = False


class NoRoom(BuildFailed):
    """The build would fit on its own but not beside the ones running, and they went on for too long: nothing is wrong,
    so it's neither recorded nor backed off, and it runs again when one of them ends. <beside>: the job_keys (jobs.py)
    of those builds."""

    def __init__(self, stage, step, detail, beside=()):
        super().__init__(stage, step, detail)
        self.record = False
        self.beside = set(beside)


class NotOurs(RuntimeError):
    """The guest with an instance's VMID isn't the one that was to be destroyed: left alone."""


class OtherName(NotOurs):
    """It has our tag, but not the name our instances have: a copy of one, or made before naming.instance_prefix was
    changed. No clean-up will ever take it."""


class OutputCut(Exception):
    """exec_large's output didn't arrive whole, or can't be taken: over its limit, a read short, cut, not base64 or
    past READ_DEADLINE, a sha256 that doesn't match, or not UTF-8. Never half of it."""


class AgentError(subprocess.CalledProcessError):
    """A failed guest-agent call, handled as the CalledProcessError it was; its stderr names the VM and the step."""

    def __str__(self):
        return self.stderr


def agent_refused(e):
    """The agent refused a command (guest-exec or guest-exec-status) while frozen (AGENT_FROZEN_WAIT)."""
    return isinstance(e, subprocess.CalledProcessError) and "has been disabled" in f"{e.stderr or ''}{e.output or ''}"


def start_refused(e):
    """The agent refused to start the command (guest-exec, not guest-exec-status): nothing ran."""
    return (isinstance(e, subprocess.CalledProcessError)
            and "Command guest-exec has been disabled" in f"{e.stderr or ''}{e.output or ''}")


def refused_why(e):
    """What a failed `qm guest exec` tells about a frozen agent, for an error that never shows the exception text."""
    if start_refused(e):
        return f", start still refused after {AGENT_FROZEN_WAIT} s, nothing ran"
    return ", its status poll refused: it may have run" if agent_refused(e) else ""


def substitute(value, params):
    """{{ name }} → the parameter's value, in strings anywhere inside a step's inputs."""
    if isinstance(value, str):
        return config.PLACEHOLDER.sub(lambda m: params.get(m.group(1), m.group(0)), value)
    if isinstance(value, list):
        return [substitute(v, params) for v in value]
    if isinstance(value, dict):
        return {k: substitute(v, params) for k, v in value.items()}
    return value


def component_params(tree, c, resolved):
    """A recipe's component entry → {parameter: value}: the recipe's values, resolved sources (the field asked for,
    the version by default; a pinned one's pin, which build() has checked is the source's version), then defaults."""
    declared = {}
    for p in tree["components"][c["name"]][str(c["version"])].get("parameters") or []:
        (k, spec), = p.items()
        declared[k] = spec
    out = {k: spec["default"] for k, spec in declared.items() if "default" in spec}
    for k, v in (c.get("parameters") or {}).items():
        out[k] = (v["pin"] if "pin" in v else resolved[v["resolve"]][v.get("field", "version")]) \
            if isinstance(v, dict) else v
    return out


def stale_pins(recipe, resolved):
    """[(source, pinned, current)] for each {resolve: …, pin: …} parameter whose source has moved on."""
    out = []
    for c in recipe["components"]:
        for v in (c.get("parameters") or {}).values():
            if isinstance(v, dict) and "pin" in v and resolved[v["resolve"]]["version"] != v["pin"]:
                out.append((v["resolve"], v["pin"], resolved[v["resolve"]]["version"]))
    return sorted(set(out))


def step_script(action, inputs):
    """The bash a step runs inside the instance. ExecuteBash: its commands, stopping at the first that fails (as
    AWSTOE does) and saying where on stderr: its line in the step's `commands`, from 1 (one per command, unless a
    command spans lines). Only the line's number, never its text: a silent check (`test`, `grep -q`) otherwise fails
    with an empty log, and the outputs' tail goes to Slack. The file actions:
    mkdir/chmod/chown/a quoted write."""
    q = lambda x: "'" + str(x).replace("'", "'\\''") + "'"
    if action == "ExecuteBash":
        # Line 1 is set, line 2 the trap, so the commands' line n is the script's n + 2. The trap runs where set -e
        # stops the script, and only there (not in an if, a || or a $(…)). No set -E: it would also fire inside a
        # $(…) whose failure the step handles, a false line; so a failure inside a function a step defines
        # still stops it without the line. Its stderr always has the line, last in the ❌ post's
        # tail (pipeline.step_output: stdout's last lines, then stderr's).
        return ("set -euo pipefail\n"
                "trap 'echo \"step: failed at line $((LINENO - 2)) of its commands (exit $?)\" >&2' ERR\n"
                + "\n".join(inputs["commands"]) + "\n")
    lines = ["set -euo pipefail"]
    for i in inputs:
        path = q(i["path"])
        if action == "CreateFolder":
            lines.append(f"mkdir -p {path}")
        elif action == "CreateFile":
            if i.get("overwrite") is False:
                lines.append(f"[ -e {path} ] || printf %s {q(i.get('content', ''))} > {path}")
            else:
                lines.append(f"printf %s {q(i.get('content', ''))} > {path}")
        elif action == "SetFilePermissions" and i.get("recursive"):
            lines.append(f"chmod -R {q(i['permissions'])} {path}")
        if action in ("CreateFolder", "CreateFile", "SetFilePermissions"):
            if "permissions" in i and not (action == "SetFilePermissions" and i.get("recursive")):
                lines.append(f"chmod {q(i['permissions'])} {path}")
            if "owner" in i or "group" in i:
                lines.append(f"chown {q(i.get('owner', ''))}:{q(i.get('group', ''))} {path}")
    return "\n".join(lines) + "\n"


class Instance:
    """A build or test VM on <node> (this one, or the infrastructure's preferredNode), driven through its guest agent
    (no SSH keys, no address needed); its qm commands run on that node."""
    cut = ()   # the streams the agent cut in the last exec(): see exec and stdout_cut

    def __init__(self, node, vmid, name, log, made_by=None):
        """<made_by>: the build's owner token (owner.owner_token), written in the instance's note as it's made; only an
        instance with that note is destroyed."""
        self.node, self.vmid, self.name, self.log, self.made_by = node, vmid, name, log, made_by

    def note(self):
        """create's options for the note that names its owner, none without one."""
        return ["--description", owner.owner_note(self.made_by)] if self.made_by else []

    def run(self, argv, timeout=300, input=None):
        return pve.run_on(self.node, argv, timeout, input)

    def config(self):
        return pve.pvesh_json("get", f"/nodes/{self.node}/qemu/{self.vmid}/config")

    def create(self, source, infra, disk_gib_want, image=False, bootstrap=""):
        """<image>: ignored for a VM (Container.create's). <bootstrap>: a /bin/sh script run once the agent is up,
        before anything else (a build instance's Family.bootstrap; "" for none)."""
        create_guest(f"VM {self.vmid}", self.node, [
             pve.QM, "create", str(self.vmid), "--name", self.name, "--tags", TAG,
             "--memory", str(infra["memoryMiB"]), "--cores", str(infra["cores"]), "--cpu", "host",
             "--ostype", "l26", "--scsihw", "virtio-scsi-single",
             "--scsi0", f"{DISK_STORAGE}:0,import-from={source},discard=on",
             "--ide2", f"{DISK_STORAGE}:cloudinit", "--boot", "order=scsi0",
             "--serial0", "socket", "--vga", "serial0", "--agent", "enabled=1",
             "--net0", "virtio,bridge=" + infra["network"]["bridge"]
             + (f",tag={infra['network']['vlan']}" if infra["network"]["vlan"] else ""),
             "--ipconfig0", "ip=dhcp", "--cicustom", f"user={SNIPPET}", "--onboot", "0", *self.note()],
             CREATE_LIMIT)
        # Grow to the recipe's size; a test instance from our own export is already that size, and qm refuses a
        # resize to the size a disk has.
        if disk_gib(self.config()["scsi0"]) < disk_gib_want:
            self.run([pve.QM, "disk", "resize", str(self.vmid), "scsi0", f"{disk_gib_want}G"])
        self.run([pve.QM, "start", str(self.vmid)], timeout=120)
        self.log.line(f"{self.name}: VM {self.vmid} created from {source}, started")
        self.wait_agent()
        self.run_bootstrap(bootstrap)

    def run_bootstrap(self, bootstrap):
        """<bootstrap> (Family.bootstrap) through /bin/sh, its log step build-bootstrap; BuildFailed if it fails.
        Nothing for an empty one."""
        if not bootstrap:
            return
        code, out, err = self.exec(bootstrap, BOOTSTRAP_TIMEOUT, "build-bootstrap", shell="sh")
        self.log.step("build-bootstrap", out, err)
        if code != 0:
            raise BuildFailed("build", "bootstrap", ("timed out" if code is None else f"exit {code}") + "\n"
                              + common.tail(err or out))
        self.log.line("build-bootstrap: ok")

    def wait_agent(self):
        """Until the guest agent runs a command, not only answers a ping, and cloud-init has finished: an EL build
        instance's agent answers a ping while it still refuses guest-exec, and cloud-init then restarts it to lift
        that (EL_AGENT), so the first real exec would race the restart; and cloud-init's package stage can upgrade the
        agent, whose package restarts it then. Each try is a ping, then `true` through guest-exec, then
        CLOUD_INIT_DONE, each of which must exit 0 within AGENT_PROBE_WAIT; any failure (refused, the agent gone
        mid-restart, its PID lost, cloud-init still running) is tried again 5 s later, for about AGENT_WAIT in all:
        the deadline is checked only between tries, and one try (a ping, then two probes of an exec start, 30 s each,
        and AGENT_PROBE_WAIT of status polls) can run about 210 s past it. Once guest-exec works the
        allow-list is empty, so EL_AGENT restarts it no more; once cloud-init has finished, nothing of its first boot
        does either."""
        end = time.monotonic() + AGENT_WAIT
        while True:
            why = "guest agent not running commands"   # this try's: the deadline names the last try's
            try:
                self.run([pve.QM, "agent", str(self.vmid), "ping"], timeout=30)
                if self.agent_runs():
                    if self.agent_runs(CLOUD_INIT_DONE):
                        break
                    why = "cloud-init still running"
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
                pass   # ValueError (bad JSON), KeyError and TypeError (no pid): an agent going away mid-answer
            if time.monotonic() > end:
                raise BuildFailed("boot", self.name, f"{why} after {AGENT_WAIT} s" + (
                    "" if why.startswith("cloud-init") else
                    " (on AlmaLinux or Rocky Linux, a failed load of its SELinux module leaves guest-exec refused: "
                    "the instance's console, `qm terminal`, shows pvebakery's message)"))
            time.sleep(5)
        self.log.line(f"{self.name}: guest agent up")

    def agent_runs(self, script=None):
        """`true` through guest-exec, or <script> run by sh (its input-data), exits 0 within AGENT_PROBE_WAIT
        (wait_agent's probes). One try each: no AGENT_FROZEN_WAIT retry here, wait_agent tries again. Raises as pvesh
        does."""
        api = f"/nodes/{self.node}/qemu/{self.vmid}/agent"
        argv = ("--command", "true") if script is None else ("--command", "sh", "--input-data", script)
        pid = pve.pvesh_json("create", f"{api}/exec", *argv, timeout=30)["pid"]
        end = time.monotonic() + AGENT_PROBE_WAIT
        while True:
            st = pve.pvesh_json("get", f"{api}/exec-status", "--pid", str(pid), timeout=30)
            if st.get("exited"):
                return st.get("exitcode") == 0
            if time.monotonic() > end:
                return False
            time.sleep(EXEC_POLL)

    def agent(self, step, method, sub, *args):
        """One call to /agent/<sub> (exec, exec-status), tried again while the agent refuses it (AGENT_FROZEN_WAIT).
        Raises AgentError naming the VM, its node and <step>."""
        end = time.monotonic() + AGENT_FROZEN_WAIT
        while True:
            try:
                return pve.pvesh_json(method, f"/nodes/{self.node}/qemu/{self.vmid}/agent/{sub}", *args)
            except subprocess.CalledProcessError as e:
                if agent_refused(e) and time.monotonic() < end:
                    time.sleep(EXEC_POLL)
                    continue
                refused = f" (still refused after {AGENT_FROZEN_WAIT} s)" if agent_refused(e) else ""
                raise AgentError(e.returncode, e.cmd[:3], e.output,
                                 f"VM {self.vmid} ({self.name}) on {self.node}, {step}: agent {sub}{refused}: "
                                 f"{' '.join(str(e.stderr or '').split())}") from None

    def agent_stdin(self, argv, input, timeout):
        """`qm guest exec --pass-stdin` (<argv>, here or over SSH) fed <input>; its stdout. Tried again only while the
        agent refuses its start (AGENT_FROZEN_WAIT), never after a refused status poll: by then the command runs.
        Raises as subprocess.run does, which never carries <input>."""
        end = time.monotonic() + AGENT_FROZEN_WAIT
        while True:
            try:
                return subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout,
                                      check=True).stdout
            except subprocess.CalledProcessError as e:
                if not (start_refused(e) and time.monotonic() < end):
                    raise
                time.sleep(EXEC_POLL)

    def exec(self, script, timeout, step="exec", shell="bash"):
        """Run a bash script as root inside; returns (exit code or None if it ran out of time, stdout, stderr).
        <step> names it in an agent error. <shell> "sh": run by /bin/sh instead, for a family's bootstrap, which puts
        bash in an image that has none (Family.bootstrap). Out of time, the script is left running (the agent has no
        kill): the build fails, and with terminateOnFailure (default.yml) the instance is destroyed with it; kept for a
        look (false), it may still be running.

        The agent hands input-data to bash on stdin, so a command in the script that reads stdin would eat the rest
        of it. The script goes into a file first (a heredoc with a random delimiter) and runs from there with stdin
        from /dev/null, under umask 022 as a container's pct exec and a root login are: Rocky Linux 10's agent runs
        with UMask=0077 (AlmaLinux 10's, the same RHEL package, not checked), so a component's `mkdir -p` made every
        missing parent 0700 there. A launched guest's commands (Guest is an Instance) get the same umask. Proxmox's
        agent code refuses input-data that isn't ASCII, so a script that isn't is refused here, with where, before
        anything runs (containers' pct exec takes any bytes on stdin).

        Output the agent cut (its exec-status out-truncated or err-truncated) comes back as it is, the exit code
        unchanged, with self.cut naming the streams cut ("stdout", "stderr"; () when none), so a step that only reads
        the exit code (a component phase, a health or handover check) behaves as before. A caller that parses the
        stdout refuses it with stdout_cut(), or would count less than there was without noticing."""
        self.cut = ()
        delim = "BAKE_EOF_" + os.urandom(8).hex()
        while delim in script:
            delim = "BAKE_EOF_" + os.urandom(8).hex()
        wrapped = (f"umask 022\nf=$(mktemp)\ncat > \"$f\" <<'{delim}'\n{script}\n{delim}\n"
                   f'{shell} "$f" </dev/null\nrc=$?\nrm -f "$f"\nexit $rc\n')
        if len(wrapped.encode()) > config.AGENT_INPUT_MAX:   # Proxmox would refuse it; say why, before anything runs
            raise BuildFailed(step.split("-", 1)[0], step, f"{len(wrapped.encode())} bytes of input-data, over "
                              f"the agent's {config.AGENT_INPUT_MAX}")
        bad = config.non_ascii(script)   # Proxmox refuses it ("Wide character in subroutine entry"); say where, first
        if bad:
            raise BuildFailed(step.split("-", 1)[0], step, f"non-ASCII character U+{ord(bad[0]):04X} on line {bad[1]} "
                              "of the script: the guest agent takes ASCII input-data only")
        start = self.agent(step, "create", "exec", "--command", shell, "--input-data", wrapped)
        pid = start["pid"]
        end = time.monotonic() + timeout
        while True:
            st = self.agent(step, "get", "exec-status", "--pid", str(pid))
            if st.get("exited"):
                # the agent keeps only the start of a stream over its limit
                self.cut = tuple(n for k, n in (("out-truncated", "stdout"), ("err-truncated", "stderr")) if st.get(k))
                code = st.get("exitcode")
                return (code if code is not None else -1), st.get("out-data", ""), st.get("err-data", "")
            if time.monotonic() > end:
                return None, st.get("out-data", ""), st.get("err-data", "")
            time.sleep(EXEC_POLL)

    def read_chunk(self):
        """Bytes of a file exec_large reads back per call: what one exec-status answer carries safely."""
        return config.AGENT_OUTPUT_CHUNK

    def exec_large(self, script, timeout, step="exec", limit=None):
        """exec() for a script whose stdout may be more than one exec-status answer carries (config.AGENT_OUTPUT_CHUNK).
        Its stdout goes to a file in the instance's /run (a tmpfs on every parent here, all systemd ones, so never in
        the image; 0600, a new random name), which reports only its size and sha256; the file is read back
        read_chunk() bytes per call (as base64), checked against both, and removed, whatever happened (a failing
        script, a bad read, an agent error). Returns (exit code or None if it ran out of time, stdout, stderr) as exec
        does; <timeout> is the script's, each read gets READ_TIMEOUT more (a read whose agent call fails is tried
        READ_RETRIES more times), and all the reads together READ_DEADLINE. A failing or timed-out script returns no
        stdout (its stderr still comes back). Output over <limit> bytes (common.OUTPUT_MAX by default), a chunk short,
        cut or not base64, reads past READ_DEADLINE, a sha256 that doesn't match, or output that isn't UTF-8 raises
        OutputCut: the output arrives whole or not at all. An agent error that outlasts the retries is raised as it
        is."""
        limit = common.OUTPUT_MAX if limit is None else limit
        out_file = f"/run/{config.UNIT_PREFIX}-out-{os.urandom(8).hex()}"   # GUEST_PATH-safe: inside single quotes
        delim = "BAKE_EOF_" + os.urandom(8).hex()
        while delim in script:
            delim = "BAKE_EOF_" + os.urandom(8).hex()
        wrapped = (f"umask 077\no='{out_file}'\ns=$(mktemp)\ncat > \"$s\" <<'{delim}'\n{script}\n{delim}\n"
                   # set -C: the script never writes into a regular file already there (left alone, the script not
                   # run; set -C's O_EXCL still opens a FIFO or device there, or a link to one, which a random name in
                   # root's /run won't be). Exit 97, which only stderr tells from the script's own 97.
                   '( set -C; : > "$o" ) || { echo "exec_large: $o is already there" >&2; rm -f "$s"; exit 97; }\n'
                   'bash "$s" >> "$o" </dev/null\nrc=$?\nrm -f "$s"\n'
                   'if [ "$rc" -ne 0 ]; then rm -f "$o"; exit "$rc"; fi\n'
                   'echo "$(stat -c %s "$o") $(sha256sum < "$o" | cut -c1-64)"\n')
        try:
            code, out, err = self.exec(wrapped, timeout, step)
            if code != 0:   # the file is removed below (a timed-out script still writing keeps only its open file)
                return code, "", err
            m = re.fullmatch(r"([0-9]{1,15}) ([0-9a-f]{64})\n?", out or "")
            if not m:
                raise OutputCut("no size and sha256 for the output")
            size, want = int(m.group(1)), m.group(2)
            if size > limit:
                raise OutputCut(f"{size} bytes of output, over {limit}")
            data, chunk = bytearray(), self.read_chunk()
            end = time.monotonic() + READ_DEADLINE
            while len(data) < size:
                n = min(chunk, size - len(data))
                for attempt in range(READ_RETRIES + 1):
                    left = end - time.monotonic()
                    if left <= 0:
                        raise OutputCut(f"the reads took over {READ_DEADLINE} s (stopped at byte {len(data)})")
                    try:
                        c, o, _ = self.exec(f"tail -c +{len(data) + 1} '{out_file}' | head -c {n} | base64 -w0\n",
                                            max(1, min(READ_TIMEOUT, int(left))), step)
                        break
                    except AgentError as e:
                        if attempt == READ_RETRIES:
                            raise
                        self.log.line(f"{self.name}: the read at byte {len(data)} failed ({e}): trying it again")
                if c is None and time.monotonic() >= end:
                    raise OutputCut(f"the reads took over {READ_DEADLINE} s (stopped at byte {len(data)})")
                if c != 0:
                    raise OutputCut(f"the read at byte {len(data)} " + ("timed out" if c is None else f"exited {c}"))
                try:
                    part = base64.b64decode((o or "").strip(), validate=True)
                except ValueError:
                    raise OutputCut(f"the read at byte {len(data)} isn't base64") from None
                if len(part) != n:
                    raise OutputCut(f"the read at byte {len(data)} gave {len(part)} bytes of {n}")
                data += part
            if hashlib.sha256(data).hexdigest() != want:
                raise OutputCut(f"{size} bytes that don't match their sha256")
        finally:
            # The instance's own tmpfs: a removal that fails leaves it for the shutdown. Not BuildFailed: this fixed
            # script can't be refused, so one here is systemd stopping the run, which must go on up. Anything else (an
            # agent answer that isn't its JSON included) never replaces the output, or the error, above.
            try:
                self.exec(f"rm -f '{out_file}'\n", READ_TIMEOUT, step)
            except BuildFailed:
                raise
            except Exception as e:
                self.log.line(f"{self.name}: {out_file} not removed ({type(e).__name__}); it goes at the shutdown")
        try:
            return code, data.decode("utf-8"), err
        except UnicodeDecodeError:
            raise OutputCut(f"{size} bytes that aren't UTF-8") from None

    def disk(self):
        return self.config()["scsi0"].split(",", 1)[0]

    def write_file(self, path, content, stage="refresh", public=False):
        """A secret into the guest without it ever being a command-line argument (readable in /proc by any local
        user) or in an error message: `qm guest exec --pass-stdin` on the guest's node (over the nodes' pinned
        root SSH when that isn't this one), the content on stdin, the guest writing it 0600 itself. `public`: a
        file anyone in the guest may read (a template's `files`), 0644, swapped in by a rename so a reader never
        sees half of it. Paths are GUEST_PATH (checked), safe inside the single quotes."""
        local = pve.here()
        tmp = path + config.TEMP_SUFFIX
        write = (f"umask 022 && mkdir -p {os.path.dirname(path)} && cat > {tmp} && "
                 f"chmod 644 {tmp} && mv -f {tmp} {path}" if public else
                 secret_write(path))
        qm = (f"{pve.QM if self.node == local else 'qm'} guest exec {self.vmid} --pass-stdin 1 --timeout 60 -- "
              f"/bin/sh -c '{write}'")
        argv = shlex.split(qm) if self.node == local else pve.node_ssh(self.node, f"root@{self.node}", qm)
        try:
            out = self.agent_stdin(argv, content, 120)
            code = json.loads(out).get("exitcode")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, AttributeError) as e:
            # Never the exception's text: a CalledProcessError's would be fine, but keep one rule for secrets.
            raise BuildFailed(stage, "secrets", f"VM {self.vmid} on {self.node}: {os.path.basename(path)} not written "
                              f"({type(e).__name__}{refused_why(e)})") from None
        if code != 0:
            raise BuildFailed(stage, "secrets", f"VM {self.vmid} on {self.node}: {os.path.basename(path)} not written "
                              f"(exit {code})")

    def reboot(self):
        self.run([pve.QM, "reboot", str(self.vmid), "--timeout", str(SHUTDOWN_TIMEOUT)], timeout=SHUTDOWN_TIMEOUT + 60)
        self.wait_agent()   # the next step needs the agent back

    def shutdown(self):
        self.run([pve.QM, "shutdown", str(self.vmid), "--timeout", str(SHUTDOWN_TIMEOUT)],
                 timeout=SHUTDOWN_TIMEOUT + 60)
        st = pve.pvesh_json("get", f"/nodes/{self.node}/qemu/{self.vmid}/status/current")
        if st.get("status") != "stopped":
            raise BuildFailed("build", "shutdown", f"{self.name} still {st.get('status')} after shutdown")

    def export(self, out_file):
        """The stopped instance's disk as a qcow2 at <out_file>."""
        # DISK_STORAGE must be a zfspool: a zvol's device stays while the volume exists, also with the VM stopped
        # (an LVM-thin volume would be deactivated at shutdown). Checked, not assumed.
        if pve.pvesh_json("get", f"/nodes/{self.node}/storage/{DISK_STORAGE}/status").get("type") != "zfspool":
            raise BuildFailed("build", "export", f"{DISK_STORAGE} isn't a zfspool; the export reads the zvol directly")
        src = self.run([pve.PVESM, "path", self.disk()]).strip()
        try:
            self.run(["test", "-e", src])
        except subprocess.CalledProcessError:
            raise BuildFailed("build", "export", f"{src} not there after shutdown") from None
        # -f raw: never let qemu-img guess the format of bytes the guest wrote (a qcow2 header there could name a
        # backing file on this node).
        self.run([pve.QEMU_IMG, "convert", "-f", "raw", "-O", "qcow2", src, out_file + ".part"], timeout=1800)
        self.run(["mv", "-f", out_file + ".part", out_file])

    def destroy(self):
        destroy_vm(self.node, self.vmid, self.log, self.made_by)


# An LXC build: the same stages with a container, driven by `pct exec` instead of the guest agent, exported as a
# root-filesystem tarball.
ID_MAP = ("-m", "u:0:100000:65536", "-m", "g:0:100000:65536")   # an unprivileged container's: host 100000 is its root
CT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
READY_WAIT = 300   # seconds for a new container's boot and its DHCP lease
# systemd says when boot is done (networking.service waits for the lease); the route check covers a degraded boot, and
# is all there is under OpenRC (no systemctl: the wait fails at once and is ignored). The default route is read from
# the whole table (`^default `), which iproute2's ip and BusyBox's (Alpine) both print alike; BusyBox's ip takes
# `default` as a prefix of length 0, which could match every route (its get_prefix_1, BusyBox 1.37.0, checked
# 2026-12-17).
CT_READY = f"""set -eu
timeout {READY_WAIT} systemctl is-system-running --wait >/dev/null 2>&1 || true
for i in $(seq 1 60); do
  ip -4 route show | grep -q '^default ' && exit 0
  sleep 1
done
echo "no default route" >&2
exit 1
"""
# The container's seal (no cloud-init): the machine-id emptied, so systemd writes a new one at boot (an empty one is no
# first boot: pct create, or a refresh, deletes the file, which makes a guest's first start a first boot); the host keys
# come from `pct create` or the launch template. The shutdown that follows writes nothing under /var/log (the node
# never deletes inside the container's tree): from here the journal lives in /run only (a runtime drop-in, gone with
# the container, so nothing in the image to undo), and utmp's shutdown record is written now, before the logs go. The
# deb family's (integrity.FAMILIES), as SEAL and UPGRADE below; the rpm family's are the *_DNF ones after them, and
# the apk family's the *_APK ones.
SEAL_LXC = """set -eu
mkdir -p /run/systemd/journald.conf.d
printf '[Journal]\\nStorage=volatile\\n' > /run/systemd/journald.conf.d/@SEAL_DROPIN@
systemctl restart systemd-journald
systemctl stop systemd-update-utmp.service 2>/dev/null || true
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /root/.bash_history
rm -f /etc/ssh/ssh_host_*
: > /etc/machine-id
rm -f /var/lib/dbus/machine-id
journalctl --rotate >/dev/null 2>&1 || true
journalctl --vacuum-time=1s >/dev/null 2>&1 || true
find /var/log -type f -delete
sync
"""
# The build's logs, out of a deb- or rpm-family VM image. Published images held the build's lines in dpkg's and apt's
# logs, wtmp and the journal (Debian 13, 2026-12-24), and in the audit log, messages and dnf's own (Rocky Linux 10,
# 2026-12-23), so every guest did. Emptied, not deleted, as SEAL_APK's: a daemon (auditd, rsyslog) still has its log
# open and appends to it, and each file keeps its mode, owner and label. The journal's files aren't truncated under
# journald: rotated, then the archived ones (their names have an @) deleted by name, since journalctl --vacuum-time
# opens only the directory named for the machine ID (sd-journal.c, systemd 257), which cloud-init has just cleared, and
# so deletes nothing. What the baseline and the shutdown that follow log stays in the image.
SEAL_LOGS = """journalctl --rotate >/dev/null 2>&1 || echo "journal not rotated: the image may keep the build's"
if [ -d /var/log/journal ]; then
  find /var/log/journal -type f -name '*@*' -delete
fi
find /var/log -path /var/log/journal -prune -o -type f -exec truncate -c -s 0 {} +
"""
# A VM's seal: apt's cache and lists, temporary files, root's history and the host keys gone, and cloud-init's state,
# logs and the machine-id cleaned, so a guest's first boot is cloud-init's first, then the logs emptied (SEAL_LOGS). The
# deb family's (integrity.FAMILIES).
SEAL = """set -eu
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /root/.bash_history
rm -f /etc/ssh/ssh_host_*
cloud-init clean --logs --machine-id
""" + SEAL_LOGS + """\
fstrim -a || true
sync
"""
# First boot: cloud-init (which installed the agent) may still be finishing, and apt-daily can hold the dpkg lock; wait
# for both rather than fail on a lock, since a failed build isn't retried with the same inputs. Debian's agent package
# restarts the agent on an upgrade, as EL's does (UPGRADE_DNF), which would stop this step with it: Debian 13's and
# Ubuntu 24.04's qemu packaging build it with debhelper compat 13 and `dh_installsystemd -pqemu-guest-agent
# --no-enable`, whose postinst restarts the unit on an upgrade through deb-systemd-invoke (qemu 1:10.0.13+ds-0+deb13u1
# and 1:8.2.2+ds-0ubuntu1.20, checked 2026-12-18). deb-systemd-invoke and invoke-rc.d ask /usr/sbin/policy-rc.d first
# and skip an action it answers 101 for (init-system-helpers 1.69's), so for this step a policy-rc.d answers 101 for
# the agent's unit and leaves every other one to the image's own policy-rc.d (none in Debian's and Ubuntu's cloud
# images; one there is moved aside, called for the rest, and put back). needrestart (in Ubuntu's images, not Debian's)
# would restart services after the upgrade; NEEDRESTART_SUSPEND turns its apt hook off (needrestart 3.6's and 3.11's
# apt-pinvoke). The build instance goes on with the agent it started with until it next boots (the kernel restart
# after this step, when there is one); the image boots the new one. In a container (no agent) the policy-rc.d is
# harmless and gone with the step. The suspension covers this step and the old kernels' purge only: a component's
# own apt runs needrestart's hook unsuspended, which can't restart the agent under it either, since Ubuntu noble's
# needrestart (since 3.6-7ubuntu4.1, LP 2067482's 0002-defer-restarting-the-service-that-called-needrestart patch)
# defers the unit whose cgroup called it, and a step's commands run under guest-exec in qemu-guest-agent.service's.
UPGRADE = """set -eu
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
cloud-init status --wait >/dev/null || true
pol=/usr/sbin/policy-rc.d
put_back() {
  rm -f "$pol"
  if [ -e "$pol.pvebakery" ]; then mv "$pol.pvebakery" "$pol"; fi
}
if [ -e "$pol.pvebakery" ]; then echo "$pol.pvebakery is there already" >&2; exit 1; fi
if [ -e "$pol" ]; then mv "$pol" "$pol.pvebakery"; fi
trap put_back EXIT
cat > "$pol" <<'PVEBAKERY_POLICY_EOF'
#!/bin/sh
# pvebakery's, for the build's apt full-upgrade only: the agent the build runs under isn't restarted.
for a in "$@"; do
  case "$a" in
    --*) ;;
    qemu-guest-agent|qemu-guest-agent.service) exit 101 ;;
    *) break ;;
  esac
done
if [ -x /usr/sbin/policy-rc.d.pvebakery ]; then exec /usr/sbin/policy-rc.d.pvebakery "$@"; fi
exit 0
PVEBAKERY_POLICY_EOF
chmod 0755 "$pol"
apt-get -o DPkg::Lock::Timeout=600 update
apt-get -o DPkg::Lock::Timeout=600 -y -o Dpkg::Options::=--force-confold full-upgrade
"""
# The deb family's kernels, in a VM (a container has none). Debian's and Ubuntu's kernel packages carry the kernel's
# release in their name (linux-image-6.12.113+deb13-cloud-amd64; linux-image-6.8.0-90-generic with Ubuntu's
# linux-modules-6.8.0-90-generic, linux-modules-extra-6.8.0-90-generic and linux-headers-6.8.0-90 beside it), so an
# upgrade that brings a newer kernel installs it beside the parent's and the metapackage (linux-image-cloud-amd64,
# linux-virtual) moves to it; apt's autoremove would keep the parent's too (apt-auto-removal keeps the newest two). Left
# there, the image carries a kernel it never boots and the CVE scan counts the old package's fixed CVEs
# (https://github.com/sethkor/pvebakery/issues/140). grub's default entry boots the newest installed kernel
# (grub-mkconfig sorts them by version). KERNEL_BOOTS_DEB exits 0 when the instance runs that one, 10 when it doesn't
# (the build restarts it). OLD_KERNELS_DEB then checks the running kernel is the newest installed and purges every
# package of each older kernel: those named for its release or its version without the flavour (6.12.111+deb13,
# 6.8.0-89; Ubuntu's flavourless headers, Debian's -common headers and kbuild), never a metapackage, with no autoremove,
# and fails if the purge took any other package or left a kernel but the running one. An older kernel of the running
# one's version (another flavour) is refused rather than guessed at.
# Only a new release is caught: an upgrade that replaces the running release's own package in place (a rebuild
# under the same name, rare, as Debian's and Ubuntu's names change with every kernel update) isn't restarted into.
# Debug images (-dbg) and Debian's unsigned builds (-unsigned) aren't kernels of their own here.
KERNEL_BOOTS_DEB = r"""set -eu
export LC_ALL=C
running=$(uname -r)
boots=$({ dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'linux-image-[0-9]*' 2>/dev/null || true; } |
  awk 'substr($1, 2, 1) == "i" && $2 !~ /-(unsigned|dbg)$/ { sub(/^linux-image-/, "", $2); print $2 }' |
  sort -V | tail -n 1)
if [ -z "$boots" ]; then
  echo "no linux-image package installed" >&2
  exit 1
fi
echo "running $running, boots $boots"
[ "$boots" = "$running" ] || exit 10
"""
OLD_KERNELS_DEB = r"""set -euo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
running=$(uname -r)
kernels() {
  { dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'linux-image-[0-9]*' 2>/dev/null || true; } |
    awk 'substr($1, 2, 1) == "i" && $2 !~ /-(unsigned|dbg)$/ { sub(/^linux-image-/, "", $2); print $2 }' | sort -V -u
}
installed() {
  dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' | awk 'substr($1, 2, 1) == "i" { print $2 }' | sort -u
}
version() { printf '%s\n' "${1%%-[a-z]*}"; }   # the release without its flavour: 6.12.111+deb13, 6.8.0-89
all=$(kernels)
newest=$(printf '%s\n' "$all" | tail -n 1)
if [ "$newest" != "$running" ]; then
  echo "running $running, but the newest kernel installed is ${newest:-none}" >&2
  exit 1
fi
old=$(printf '%s\n' "$all" | grep -vxF "$running" || true)
if [ -z "$old" ]; then
  echo "kernel $running, the only one"
  exit 0
fi
versions=""
for k in $old; do
  if [ "$(version "$k")" = "$(version "$running")" ]; then
    echo "kernel $k is the running kernel's version in another flavour: not removed" >&2
    exit 1
  fi
  versions="$versions $(version "$k")"
done
pkgs=$(installed | awk -v vs="$versions" 'BEGIN { n = split(vs, v, " ") }
  /^linux-/ { for (i = 1; i <= n; i++) { s = "-" v[i]; p = index($0, s); e = p + length(s)
    if (p && (e > length($0) || substr($0, e, 1) == "-")) { print; next } } }')
if [ -z "$pkgs" ]; then
  echo "no package of kernel $(echo $old)" >&2
  exit 1
fi
before=$(installed)
apt-get -o DPkg::Lock::Timeout=600 -y purge $pkgs
other=$(comm -23 <(comm -23 <(printf '%s\n' "$before") <(installed)) <(printf '%s\n' "$pkgs"))
if [ -n "$other" ]; then
  echo "the purge also took: $(echo $other)" >&2
  exit 1
fi
left=$(kernels)
if [ "$left" != "$running" ]; then
  echo "kernels still installed: $(echo $left)" >&2
  exit 1
fi
echo "kernel $running kept; purged $(echo $pkgs)"
"""
# The rpm family's (dnf and rpm: AlmaLinux, Rocky Linux). dnf waits for another dnf's lock by itself
# (dnf-makecache.timer's, at first boot), within the upgrade's own timeout (UPGRADE_TIMEOUT); --refresh reads the
# repositories' metadata now, not a cache the parent image was made with. A changed config file a package ships is
# written beside the site's as .rpmnew, the site's kept, as apt's --force-confold keeps it. No cloud-init in a
# container: its wait is skipped.
# The guest agent this step runs under is upgraded last, on its own, without its scriptlets: upgraded with them, its
# package would restart the agent at the end of the transaction (EL_AGENT's comment), stopping this step with it.
# On an upgrade those scriptlets do nothing else (qemu-kvm.spec: %systemd_post and %systemd_preun act only on a first
# install and a removal, %systemd_postun_with_restart only marks the unit for that restart), and the agent has no
# versioned dependency to hold the rest back. noscripts covers its whole transaction, so one that also installs a
# package new to the image (whose own scriptlets would be skipped too) fails the step, naming it. The build instance
# goes on with the agent it started with until it next boots (a kernel upgrade's reboot, after this step); the image
# boots the new one (the test instance, and every guest). No agent installed (a container): nothing to upgrade.
UPGRADE_DNF = """set -eu
cloud-init status --wait >/dev/null 2>&1 || true
dnf -y upgrade --refresh -x qemu-guest-agent
if rpm -q qemu-guest-agent >/dev/null 2>&1; then
  before=$(rpm -qa --qf '%{NAME}\\n' | sort -u)
  dnf -y --setopt=tsflags=noscripts upgrade qemu-guest-agent
  new=$(comm -13 <(printf '%s\\n' "$before") <(rpm -qa --qf '%{NAME}\\n' | sort -u))
  if [ -n "$new" ]; then
    echo "the agent's upgrade also installed ${new//$'\\n'/ }, without its scriptlets" >&2
    exit 1
  fi
fi
"""
# The rpm family's kernels, in a VM (a container has none). The kernel is an installonly package: the upgrade installs
# a newer one beside the parent's and keeps the parent's (dnf keeps up to installonly_limit kernels, and never removes
# the running one). Left there, the image carries a kernel, initramfs and modules it never boots, and the OVAL scan
# counts every CVE the newer one fixed as still there (https://github.com/sethkor/pvebakery/issues/135).
# KERNEL_BOOTS_DNF exits 0 when the instance runs the kernel the image will boot (the bootloader's default), 10 when
# it doesn't: the build restarts it then, so the components also run on the kernel the image boots. OLD_KERNELS_DNF
# then checks the running kernel is the default and the newest installed, removes the other kernels' installonly
# packages (kernel, kernel-core, kernel-modules* and the rest dnf keeps side by side, each of an old kernel's version;
# a kmod package has its own version, so it isn't one of them), with no autoremove, and fails if the removal took any
# other package or left a kernel but the running one. It then deletes every boot loader entry whose linux path isn't
# in /boot, whatever its prefix: BLS entries are named <machine-id>-<kernel>.conf, and the removal's kernel-install
# deletes only the build instance's own machine-id's, so the parent image's entry for its kernel stays behind
# (https://github.com/sethkor/pvebakery/issues/213). A linux path is relative to /boot's file system: /vmlinuz-<k>
# where /boot is its own partition, /boot/vmlinuz-<k> where it isn't. The step fails if an entry still names a missing
# kernel, or none is left for the running one (no entry at all, or only ones with no linux line: EL's grub boots
# from BLS entries, so that image wouldn't boot). No /boot/loader/entries: nothing to do.
KERNEL_BOOTS_DNF = r"""set -eu
running=$(uname -r)
boots=$(grubby --default-kernel)
boots=${boots#/boot/vmlinuz-}
echo "running $running, boots $boots"
[ "$boots" = "$running" ] || exit 10
"""
OLD_KERNELS_DNF = r"""set -euo pipefail
running=$(uname -r)
boots=$(grubby --default-kernel)
boots=${boots#/boot/vmlinuz-}
if [ "$boots" != "$running" ]; then
  echo "running $running, but the image boots $boots" >&2
  exit 1
fi
kernels() {
  rpm -qa --qf '%{NAME} %{VERSION}-%{RELEASE}.%{ARCH}\n' | awk '$1 == "kernel-core" || $1 == "kernel" {print $2}' |
    sort -V -u
}
installed() { rpm -qa --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' | sort -u; }
all=$(kernels)
newest=$(printf '%s\n' "$all" | tail -n 1)
if [ "$newest" != "$running" ]; then
  echo "running $running, but $newest is installed and newer" >&2
  exit 1
fi
old=$(printf '%s\n' "$all" | grep -vxF "$running" || true)
if [ -z "$old" ]; then
  echo "kernel $running, the only one"
else
  qf='%{name}-%{version}-%{release}.%{arch} %{version}-%{release}.%{arch}'
  pkgs=$(dnf -q --disablerepo='*' repoquery --installed --installonly --qf "$qf" |
    awk -v old="$(echo $old)" 'BEGIN { n = split(old, o, " "); for (i = 1; i <= n; i++) k[o[i]] = 1 }
      ($2 in k) { print $1 }' | sort -u)
  if [ -z "$pkgs" ]; then
    echo "dnf names no installonly package of kernel $(echo $old)" >&2
    exit 1
  fi
  before=$(installed)
  dnf -y --disablerepo='*' --setopt=clean_requirements_on_remove=False remove $pkgs
  other=$(comm -23 <(comm -23 <(printf '%s\n' "$before") <(installed)) <(printf '%s\n' "$pkgs"))
  if [ -n "$other" ]; then
    echo "the removal also took: $(echo $other)" >&2
    exit 1
  fi
  left=$(kernels)
  if [ "$left" != "$running" ]; then
    echo "kernels still installed: $(echo $left)" >&2
    exit 1
  fi
  echo "kernel $running kept; removed $(echo $pkgs)"
fi
boot=/boot
[ -d "$boot/loader/entries" ] || exit 0
missing() {   # the entries whose linux path isn't in /boot; those with no linux line are left alone
  local e l
  for e in "$boot"/loader/entries/*.conf; do
    [ -f "$e" ] || continue
    l=$(awk '$1 == "linux" { print $2; exit }' "$e")
    if [ -n "$l" ] && [ ! -e "$boot${l#/boot}" ]; then printf '%s\n' "$e"; fi
  done
}
mapfile -t stale < <(missing)
if [ ${#stale[@]} -gt 0 ]; then
  rm -f -- "${stale[@]}"
  echo "removed boot loader entries for missing kernels: ${stale[*]##*/}"
fi
mapfile -t stale < <(missing)
if [ ${#stale[@]} -gt 0 ]; then
  echo "boot loader entries still name a missing kernel: ${stale[*]##*/}" >&2
  exit 1
fi
found=""
for e in "$boot"/loader/entries/*.conf; do
  [ -f "$e" ] || continue
  l=$(awk '$1 == "linux" { print $2; exit }' "$e")
  if [ -n "$l" ] && [ "${l#/boot}" = "/vmlinuz-$running" ]; then found=$e; fi
done
if [ -z "$found" ]; then
  echo "no boot loader entry for the running kernel $running" >&2
  exit 1
fi
"""
# SELinux, where it's enforcing (a VM: Proxmox containers run none): the steps' files are written by processes in
# the guest agent's domain, so a file a component made can carry a label the policy wouldn't give it, which a
# confined service then can't read. Each one is set back to what the policy says (restorecon, over every tree a
# build writes in), here, once, rather than a full relabel at each guest's first boot (/.autorelabel: a reboot and
# minutes on every launch, and on a label the baseline doesn't record anyway). restorecon resets only a file's type,
# and not a "customizable" one a component set with chcon on purpose. A failure fails the seal.
RESTORECON = """selinux=$(getenforce 2>/dev/null || echo Disabled)
if command -v restorecon >/dev/null && [ "$selinux" != Disabled ]; then
  for d in /etc /usr /opt /var /root /home /srv /boot; do
    if [ -e "$d" ]; then restorecon -R "$d"; fi
  done
fi
"""
# kdump off in an rpm-family VM image: EL's cloud images ship kdump.service enabled, and at a guest's first boot it
# builds its crash kernel's initramfs, /boot/initramfs-<kernel>kdump.img, a new file under /boot that the baseline
# doesn't have (Rocky Linux 10, first real build, 2026-12-17). Skipping it would blind an audit to a file that boots,
# so the unit is disabled and masked instead, as NO_UPDATES_DNF does dnf's timers: masked, so nothing enables it again
# (a masked unit is never preset), and a parent without kdump gets the mask too (systemctl masks a unit that isn't
# there), so kdump installed in a guest later stays off. It runs after the components, so it masks a kdump a component
# enabled too; a recipe keeps kdump as its parent and components left it with keepKdump: true (vm_seal: KEEP_KDUMP in
# its place). A unit file of a component's own at /etc/systemd/system/kdump.service can't be masked, which fails the
# seal, as NO_UPDATES_DNF's mask does. With no kdump, the memory the kernel command line's crashkernel= reserves for
# the crash kernel is wasted, so it's removed from every kernel's entry, and from what a kernel installed later gets
# (https://github.com/sethkor/pvebakery/issues/189): `grubby --update-kernel=ALL --remove-args=crashkernel` drops
# crashkernel=<anything> from each boot entry's options, GRUB_CMDLINE_LINUX in /etc/default/grub and
# /etc/kernel/cmdline, writing that file if it isn't there (EL 10's grubby-bls, update_bls_fragment and update_args,
# checked 2026-12-18). It leaves GRUB_CMDLINE_LINUX_DEFAULT alone, where Rocky Linux 10's image has crashkernel= too
# (Rocky-10-GenericCloud-Base-10.3-20261112.0, whose build failed here, 2026-12-23), so sed drops it there, each value
# up to a space or either quote (\x27: GNU sed's '). Only where one of those names crashkernel=, so an image without it
# is left as it was; one left after the removal fails the seal.
# kdump's own reset of crashkernel= when a kernel is installed runs only while kdump.service is enabled (kexec-tools'
# changelog, CentOS Stream 10), which the mask rules out. The build instance keeps its reservation until it shuts down;
# the image boots without it. grubenv's kernelopts isn't read: EL 10's boot entries carry their options themselves
# (grubby clears kernelopts too where it's set).
CRASHKERNEL_FILES = "/boot/loader/entries/*.conf /etc/default/grub /etc/kernel/cmdline"
MASK_KDUMP = f"""systemctl disable --now kdump.service 2>/dev/null || true
systemctl mask kdump.service
rm -f /etc/systemd/system/*.wants/kdump.service
if grep -qs 'crashkernel=' {CRASHKERNEL_FILES}; then
  grubby --update-kernel=ALL --remove-args=crashkernel
  if [ -f /etc/default/grub ]; then
    sed -i -E -e '/^GRUB_CMDLINE_LINUX_DEFAULT=/s/ +crashkernel=[^ "\\x27]*//g' \\
      -e '/^GRUB_CMDLINE_LINUX_DEFAULT=/s/(["\\x27])crashkernel=[^ "\\x27]* */\\1/g' /etc/default/grub
  fi
  if grep -qs 'crashkernel=' {CRASHKERNEL_FILES}; then
    grep -s 'crashkernel=' {CRASHKERNEL_FILES} >&2 || true
    echo "crashkernel= still on the kernel command line after grubby's removal" >&2
    exit 1
  fi
  echo "crashkernel= removed from the kernel command line: no memory reserved for a crash kernel"
fi
echo "kdump.service masked: the image runs no crash kernel (keepKdump: true keeps it)"
"""
KEEP_KDUMP = """echo "kdump.service and crashkernel= kept as the parent and components left them (keepKdump: true)"
"""
# Cockpit's web console off in an rpm-family VM image: Rocky Linux 10's GenericCloud image ships cockpit.socket
# enabled (cockpit-ws 366, first real build, 2026-12-17), so every guest would listen on 9090/tcp with PAM logins,
# which no recipe asked for (https://github.com/sethkor/pvebakery/issues/186). Disabled and masked as MASK_KDUMP is:
# masked, so no preset enables it again, and a parent without cockpit gets the mask too (systemctl masks a unit that
# isn't there), so cockpit installed in a guest later stays off until its admin unmasks it. cockpit.service is
# started only by its socket. It runs after the components, so it masks a cockpit a component installed too; a recipe
# keeps the socket as its parent and components left it with keepCockpit: true (vm_seal: KEEP_COCKPIT in its place).
# A unit file of a component's own at /etc/systemd/system/cockpit.socket can't be masked, which fails the seal.
MASK_COCKPIT = """systemctl disable --now cockpit.socket 2>/dev/null || true
systemctl mask cockpit.socket
rm -f /etc/systemd/system/*.wants/cockpit.socket
echo "cockpit.socket masked: the image's guests don't listen on 9090/tcp (keepCockpit: true keeps it)"
"""
KEEP_COCKPIT = """echo "cockpit.socket kept as the parent and components left it (keepCockpit: true)"
"""
# /etc/locale.conf in an rpm-family VM image, written by the seal where nothing in the image made one, so that it's in
# the baseline and stays audited: EL's /etc/profile.d/lang.sh evaluates it in every login shell, root's included, so a
# skip would leave a file that can run commands unaudited. At a guest's first boot cloud-init's locale module (the
# rhel distro's apply_locale) reads LANG back from the file as the default, then rewrites it through its sysconfig
# writer: an existing file gets no header, and `LANG=en_US.UTF-8` comes back byte for byte, mode 0644, root's (checked
# against cloud-init's main, rhel.py, rhel_util.py and parsers/sys_conf.py, 2026-12-17). The baseline compares
# content, type, mode and owner, not the time, so a default first boot leaves it as the baseline has it. Without
# this, first boot writes it new (Rocky Linux 10, first real build, 2026-12-17). A guest whose user data sets
# another locale gets that file reported as changed, which is what it is. A file a component wrote is kept as it is
# (cloud-init may rewrite its quoting, which shows as drift: write it as `LANG=<locale>`, unquoted).
LOCALE_DNF = """if [ ! -e /etc/locale.conf ] && [ ! -L /etc/locale.conf ]; then
  printf 'LANG=en_US.UTF-8\\n' > /etc/locale.conf
  chown 0:0 /etc/locale.conf
  chmod 0644 /etc/locale.conf
fi
"""
# cloud-init's NetworkManager drop-in in an rpm-family VM image, written by the seal where the image has none, so it's
# in the baseline and stays audited by its content rather than skipped by its path
# (https://github.com/sethkor/pvebakery/issues/189): NetworkManager config can't run commands, but it can change DNS
# and connection defaults. At a guest's first boot cloud-init's NetworkManager renderer writes
# /etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf with this fixed content, mode 0600, root's
# (render_network_state: util.write_file(cloud_init_nm_conf_filename(), NM_IPV6_ADDR_GEN_CONF, 0o600); the same bytes
# in cloud-init 24.4 to 26.2, checked 2026-12-18), so a first boot leaves the file as the baseline has it, and an
# audit reports anything else written there. Rocky Linux 10's first boot wrote it new (its first real build,
# 2026-12-17). A file already there (a component's) is kept as it is; a first boot that rewrites it shows as drift.
# Only where NetworkManager's conf.d is there. A guest whose cloud-init doesn't render the network through
# NetworkManager keeps the file from the image: EUI-64 as the default IPv6 address generation mode, as cloud-init sets.
NM_IP6_DROPIN = "/etc/NetworkManager/conf.d/30-cloud-init-ip6-addr-gen-mode.conf"
NM_IP6_DROPIN_CONTENT = ("# This is generated by cloud-init. Do not edit.\n#\n[.config]\n  enable=nm-version-min:1.40\n"
                         "[connection.30-cloud-init-ip6-addr-gen-mode]\n"
                         "  # Select EUI64 to be used if the profile does not specify it.\n  ipv6.addr-gen-mode=0\n\n")
NM_DROPIN_DNF = f"""if [ -d /etc/NetworkManager/conf.d ] && [ ! -e {NM_IP6_DROPIN} ] && [ ! -L {NM_IP6_DROPIN} ]; then
  printf '%s' '{NM_IP6_DROPIN_CONTENT}' > {NM_IP6_DROPIN}
  chown 0:0 {NM_IP6_DROPIN}
  chmod 0600 {NM_IP6_DROPIN}
fi
"""
# SEAL_DNF's removal of the rpm database's -shm (below). /proc/<pid>/fd's links name each open file; one that goes away
# meanwhile is skipped.
RPMDB_SHM_RM = """if ls -l /proc/[0-9]*/fd 2>/dev/null | grep -q ' -> /usr/lib/sysimage/rpm/rpmdb[.]sqlite'; then
  echo "rpm's database is still open in a running process: its rpmdb.sqlite-shm stays in the image"
else
  rm -f /usr/lib/sysimage/rpm/rpmdb.sqlite-shm
fi
"""
# A VM's seal, as SEAL: dnf's cache, temporary files, root's history and the host keys gone (sshd-keygen@.service
# makes the guest's at its first boot), cloud-init's state, logs and the machine-id cleaned, kdump masked
# (MASK_KDUMP), Cockpit's socket masked unless the recipe keeps it (MASK_COCKPIT, vm_seal), cloud-init's default
# /etc/locale.conf and NetworkManager drop-in written (LOCALE_DNF, NM_DROPIN_DNF), the labels set back, the logs
# emptied (SEAL_LOGS).
# The rpm database's SQLite shared-memory file (integrity.RPMDB_SHM) goes too. rpm's last write leaves its WAL
# checkpointed and empty, but the build's later reads of it (the package list, dnf clean all) leave rpmdb.sqlite-shm
# behind (a published AlmaLinux 10 image held one, https://github.com/sethkor/pvebakery/issues/189). Nothing after
# that rm opens the database (nor does the baseline), so the image holds none and a guest's -shm is always its own
# SQLite's (the baseline leaves the path out either way, integrity.BASELINE_SKIP_SHM_VM_DISTRO). Safe only with no
# connection open (SQLite then rebuilds the index from the WAL), so a build instance where something still holds the
# database (a component's daemon, PackageKit say) keeps the file, and the build log says so.
SEAL_DNF = """set -eu
dnf clean all
rm -rf /var/cache/dnf/* /tmp/* /var/tmp/* /root/.bash_history
""" + RPMDB_SHM_RM + """\
rm -f /etc/ssh/ssh_host_*
cloud-init clean --logs --machine-id
""" + MASK_KDUMP + MASK_COCKPIT + LOCALE_DNF + NM_DROPIN_DNF + RESTORECON + SEAL_LOGS + """\
fstrim -a || true
sync
"""
# A container's seal, as SEAL_LXC with dnf's cache in place of apt's (and the same labels step, a no-op where
# SELinux is off, as it is in a Proxmox container). And one step more: a created container's first start is a first
# boot (pct create deletes /etc/machine-id), where systemd applies the presets in full, and EL's
# 99-default-disable.preset (`disable *`) then disabled every unit a component had enabled (hello-ct-rocky's
# hello.service on Rocky Linux 10, first real build, 2026-12-17; an empty machine-id, the seal's own, applies none).
# So every unit enabled now gets an `enable` line in a preset of ours (@PRESET@, under /etc, sorting before the
# distribution's 90- and 99- files in /usr/lib), and first boot leaves them as the build did. Only `enable` lines: what
# the build disabled stays as the distribution's presets say, and what it must keep off is masked (NO_UPDATES).
# The step itself (bash, under the seal's set -eu): first one line per template whose instances are enabled (their
# wants and requires links under /etc/systemd/system; `list-unit-files` shows such a template as indirect, and `disable
# *` would remove those links too), `enable <template> <instance> ...` (preset syntax since systemd 243), then the
# units list-unit-files calls enabled. A template with a DefaultInstance is listed both ways: its instance line comes
# first, and the first matching line wins.
PRESET_ENABLED = r"""set -o pipefail
p=/etc/systemd/system-preset/@PRESET@
mkdir -p /etc/systemd/system-preset
{
  find /etc/systemd/system -mindepth 2 -maxdepth 2 -type l \( -path '*.wants/*' -o -path '*.requires/*' \) \
    -name '*@?*.*' -printf '%f\n' | sort -u |
    awk '{ i = index($0, "@"); d = match($0, /\.[^.]*$/); k = substr($0, 1, i) substr($0, d)
           a[k] = a[k] " " substr($0, i + 1, d - i - 1); if (!(k in o)) { o[k] = ++n; ks[n] = k } }
         END { for (j = 1; j <= n; j++) print "enable " ks[j] a[ks[j]] }'
  systemctl list-unit-files --state=enabled --no-legend --no-pager | awk '{print "enable " $1}'
} > "$p.new"
mv "$p.new" "$p"
"""


# agentPermissive: false (an AlmaLinux or Rocky Linux VM recipe, for an image whose guests nothing drives through the
# agent: check refuses it with a launch template that starts guests, every one of which runs its health check through
# guest-exec; a template one only makes Proxmox templates): the seal puts back what EL_AGENT changed, so the image's
# agent is the package's again. The package's allow-list comes back from EL_AGENT's comment (the emptied line
# removed), and the permissive module is removed with -n (--noreload): the policy store and the policy file under
# /etc/selinux are rewritten, so the baseline records the image as it boots, but the running policy isn't reloaded, so
# the rest of the seal and the baseline, which still run through this agent, aren't confined mid-build. The image's
# own first boot then runs the agent confined, with the package's allow-list (no guest-exec). The build's test
# instance boots from the image with pvebakery's user data, whose EL_AGENT finds the package's list again and lifts it
# (the module loaded, the list emptied), as in the build instance, so the test stage runs as before. A list EL_AGENT
# never touched (no comment) is left as it is. The comment holds the list of the agent package the guest booted with:
# an upgrade whose package changed the file (a %config(noreplace) file, which EL_AGENT had edited) leaves the new one
# beside it as .rpmnew, so that one's FILTER_RPC_ARGS line, where it has one and it differs, replaces the line put back,
# and the build log says so. The .rpmnew itself stays, as rpm leaves it.
AGENT_CONFINED = """conf=/etc/sysconfig/qemu-ga
if grep -q '^#pvebakery: FILTER_RPC_ARGS=' "$conf" 2>/dev/null; then
  sed -i -e '/^FILTER_RPC_ARGS=$/d' -e 's/^#pvebakery: //' "$conf"
  echo "qemu-guest-agent: the package's FILTER_RPC_ARGS put back (no guest-exec in the image's guests)"
  new=$(grep '^FILTER_RPC_ARGS=..' "$conf.rpmnew" 2>/dev/null || true)
  if [ -n "$new" ] && [ "$new" != "$(grep '^FILTER_RPC_ARGS=' "$conf" || true)" ]; then
    { grep -v '^FILTER_RPC_ARGS=' "$conf" || true; printf '%s\n' "$new"; } > "$conf.pvebakery"
    cat "$conf.pvebakery" > "$conf"   # in place: the file keeps its mode and owner
    rm -f "$conf.pvebakery"
    echo "qemu-guest-agent: FILTER_RPC_ARGS from $conf.rpmnew (the upgraded package's), not the one saved before"
  fi
fi
if ! grep -q '^FILTER_RPC_ARGS=..' "$conf" 2>/dev/null; then   # emptied without the comment: a component rewrote it
  echo "qemu-guest-agent: $conf has no allow-list (FILTER_RPC_ARGS): its guests would accept guest-exec" >&2
  exit 1
fi
if command -v semodule >/dev/null; then
  modules=$(semodule -l)   # its own failure fails the seal, rather than reading as "no module"
  if printf '%s\n' "$modules" | grep -qx permissive_qemu_ga; then
    semodule -n -r permissive_qemu_ga
    echo "qemu-guest-agent: the permissive_qemu_ga module removed (agentPermissive: false)"
  fi
  modules=$(semodule -l)   # captured again: a failed listing fails the seal, never reads as "removed"
  if printf '%s\n' "$modules" | grep -qx permissive_qemu_ga; then
    echo "qemu-guest-agent: the permissive_qemu_ga module is still installed" >&2
    exit 1
  fi
fi
"""


def vm_seal(seal, recipe):
    """<seal>, a package family's VM seal (integrity.FAMILIES' `seal`), for <recipe> (its document): with
    keepCockpit: true, the rpm family's cockpit.socket mask (MASK_COCKPIT) replaced by a line saying it's kept
    (KEEP_COCKPIT); with keepKdump: true, its kdump mask and crashkernel= removal (MASK_KDUMP) likewise (KEEP_KDUMP);
    with agentPermissive: false, the agent's allow-list and SELinux domain put back as the package has them
    (AGENT_CONFINED). Any other seal has none of them, and check refuses the flags on its parents."""
    if recipe.get("agentPermissive") is False:   # before the labels are set back (RESTORECON, the seal's own)
        seal = seal.replace(RESTORECON, AGENT_CONFINED + RESTORECON)
    if recipe.get("keepCockpit"):
        seal = seal.replace(MASK_COCKPIT, KEEP_COCKPIT)
    if recipe.get("keepKdump"):
        seal = seal.replace(MASK_KDUMP, KEEP_KDUMP)
    return seal


def seal_preset():
    """The preset file PRESET_ENABLED writes, named for naming.unit_prefix (read at each call)."""
    return f"50-{config.UNIT_PREFIX}-enabled.preset"


SEAL_LXC_DNF = """set -eu
""" + PRESET_ENABLED + """mkdir -p /run/systemd/journald.conf.d
printf '[Journal]\\nStorage=volatile\\n' > /run/systemd/journald.conf.d/@SEAL_DROPIN@
systemctl restart systemd-journald
systemctl stop systemd-update-utmp.service 2>/dev/null || true
dnf clean all
rm -rf /var/cache/dnf/* /tmp/* /var/tmp/* /root/.bash_history
rm -f /etc/ssh/ssh_host_*
: > /etc/machine-id
rm -f /var/lib/dbus/machine-id
""" + RESTORECON + """journalctl --rotate >/dev/null 2>&1 || true
journalctl --vacuum-time=1s >/dev/null 2>&1 || true
find /var/log -type f -delete
sync
"""

# The apk family's (apk-tools and OpenRC: Alpine; integrity.FAMILIES). Alpine has no bash (BusyBox's ash is /bin/sh),
# and every step here runs under bash, so APK_BOOTSTRAP, run by /bin/sh in the build instance before anything else
# (Instance.create's bootstrap), installs it; a container's network may still be coming up then, so it waits for a
# default route first (BusyBox's ip, as CT_READY reads it). It stays in the image, so the test instance, every launch
# and every refresh run their steps the same way. Alpine's bash is /bin/bash, as ct_exec_args names it (aports
# 3.24-stable main/bash, --bindir=/bin, checked 2026-12-17).
APK_BOOTSTRAP = """set -eu
command -v bash >/dev/null 2>&1 && exit 0
i=0
until ip -4 route show | grep -q '^default '; do
  i=$((i + 1))
  if [ "$i" -gt 300 ]; then
    echo "no default route after 300 s: bash not installed" >&2
    exit 1
  fi
  sleep 1
done
apk --wait 600 add bash
"""
# The upgrade, as UPGRADE: cloud-init (a VM's first boot installs the agent with apk) waited for, then `apk upgrade`,
# its indexes read now (`apk update`), another apk's lock waited for (--wait, apk-tools 3.0.12's global option, as in
# Alpine 3.24 and 3.25, checked 2026-12-17). apk is non-interactive by default and keeps a configuration file the site
# changed, writing the package's beside it as .apk-new, as apt's --force-confold and dnf's .rpmnew do. GNU findutils is
# added: the integrity baseline's find uses -printf, which BusyBox's find doesn't have (BusyBox 1.37.0 in Alpine 3.24,
# 1.38.0 in 3.25, checked 2026-12-17); it stays in the image, as bash does. Its /usr/bin/find replaces BusyBox's
# link there, so root's `find` is GNU's (first real Alpine 3.25 build, 2026-12-17). apk keeps one version of each
# package, so an upgraded kernel replaces the parent's (KERNEL_BOOTS_APK). OpenRC restarts no service when its package
# is upgraded, so the guest agent this step runs under goes on as it was (the image boots the new one).
UPGRADE_APK = """set -eu
cloud-init status --wait >/dev/null 2>&1 || true
apk --wait 600 update
apk --wait 600 upgrade
apk --wait 600 add bash findutils
"""
# A VM's kernel (linux-virt in Alpine's cloud images): apk replaces a package in place, so an upgraded kernel removes
# the running one's modules (/lib/modules/<release>) and puts the new kernel where the bootloader already looks. Exit
# 10 (the build restarts the instance, so the components run on the kernel the image boots) when the running kernel's
# modules are gone; 0 when they're there. No old kernel is left beside it, so the family has no old_kernels step.
KERNEL_BOOTS_APK = r"""set -eu
running=$(uname -r)
if [ -d "/lib/modules/$running" ]; then
  echo "running $running, the kernel the image boots"
  exit 0
fi
echo "running $running, whose modules the upgrade replaced: restarting into the new kernel"
exit 10
"""
# A VM's seal, as SEAL: apk's cached indexes (/var/cache/apk: with no /etc/apk/cache link apk keeps only indexes
# there, apk-cache(5), apk-tools 3.0.12, checked 2026-12-17), temporary files, root's history (ash's and bash's) and the
# host keys gone (cloud-init makes the guest's), cloud-init's state and logs cleaned: on a system without systemd its
# --machine-id removes /etc/machine-id rather than writing "uninitialized" (cloud-init 26.2.1's cmd/clean.py, Alpine
# 3.24's, checked 2026-12-17). BusyBox's syslogd logs to files in /var/log (no journal): emptied, as
# SEAL_LOGS empties the others'. BusyBox's fstrim takes one mount point, no -a.
SEAL_APK = """set -eu
rm -rf /var/cache/apk/* /tmp/* /var/tmp/* /root/.ash_history /root/.bash_history
rm -f /etc/ssh/ssh_host_*
cloud-init clean --logs --machine-id
find /var/log -type f -exec truncate -s 0 {} +
fstrim / 2>/dev/null || true
sync
"""
# A container's seal, as SEAL_LXC: no journal; BusyBox's syslogd (OpenRC's syslog service) stopped where it runs, so
# nothing more is logged to /var/log before the shutdown, and the logs deleted; no machine-id under OpenRC (removed if
# a component left one, with D-Bus's); apk's indexes, temporary files, root's history and the host keys gone (OpenRC's
# sshd service makes a guest's at its start). OpenRC's bootmisc writes a halt record (`halt -w`) at the shutdown, which
# can leave /var/log/wtmp (bootmisc.in, OpenRC 0.63.2, checked 2026-12-17). @SEAL_DROPIN@ isn't used.
SEAL_LXC_APK = """set -eu
rc-service -s syslog stop >/dev/null 2>&1 || true
rm -rf /var/cache/apk/* /tmp/* /var/tmp/* /root/.ash_history /root/.bash_history
rm -f /etc/ssh/ssh_host_*
rm -f /etc/machine-id /var/lib/dbus/machine-id
find /var/log -type f -delete
sync
"""

# Proxmox's `pct create` randomises the minutes of root's entries in /etc/crontab and every file in /etc/cron.d
# (pve-container's Setup/Base.pm, randomize_crontab), and sets root's password entry in /etc/shadow again
# (set_user_password, for every distribution: `*` with no password given, as here, and today as its last change), so a
# container made from an image would differ from its baseline there. The shadow file goes back only if every `root:`
# entry in it is `*` too, as the build container's create left it: with any other (a password, or a lock of another
# kind, `!`) the create's stays, so an image that sets a root password never unlocks root here, and an audit reports
# it. Run as root on the container's node before its first start: the image's own copies of exactly those files
# (/etc/shadow, /etc/crontab and the entries directly in /etc/cron.d, only those the image has) extracted from the
# image over what the create wrote, as the container's mapped root (so they come out root's, with the image's modes, as
# `pct create` extracts them), by name, nothing else, and only into real directories (exit 3: refused). Names as the
# export packs them (`tar -C <root> ... .`: each starts ./), listed literally; a name with a backslash is left out (one
# with a newline, which no cron file has, fails the step). @ZSTD@ and @USERNS@: the tools as the node runs them.
ETC_RESTORE = r"""set -euo pipefail
archive=$1 root=$2
names=$(cat -- "$archive" | @ZSTD@ -q -dc | @USERNS@ tar --quoting-style=literal -tf -)
want=() shadow=0
while IFS= read -r n; do
  case $n in
    *\\*) ;;
    ./etc/shadow) shadow=1 ;;
    ./etc/crontab) want+=("$n") ;;
    ./etc/cron.d/*/*) ;;
    ./etc/cron.d/?*) want+=("$n") ;;
  esac
done <<<"$names"
if [ "$shadow" = 1 ]; then
  entries=$(cat -- "$archive" | @ZSTD@ -q -dc | @USERNS@ tar -xOf - -- ./etc/shadow)
  locked=
  while IFS= read -r n; do
    case $n in
      'root:*:'*) locked=${locked:-1} ;;
      root:*) locked=0 ;;
    esac
  done <<<"$entries"
  if [ "$locked" = 1 ]; then want+=(./etc/shadow); else echo "shadow left"; fi
fi
if [ ${#want[@]} -eq 0 ]; then exit 0; fi
# The container's tree is its mapped root's, and GNU tar follows a symlink already in the destination for a
# directory: each directory written into must be a real one, never a link (as the refresh's EXTRACT and ROOTFS check).
dirs=("$root" "$root/etc")
case " ${want[*]}" in *" ./etc/cron.d/"*) dirs+=("$root/etc/cron.d") ;; esac
for d in "${dirs[@]}"; do
  if [ -L "$d" ] || [ ! -d "$d" ]; then
    echo "${d#"$root"}: a symlink or not a directory in the container's tree; nothing written" >&2
    exit 3
  fi
done
cat -- "$archive" | @ZSTD@ -q -dc | @USERNS@ tar -xpf - -C "$root" --numeric-owner --xattrs \
  --xattrs-include='user.*' --xattrs-include='security.capability' --acls --no-recursion --no-wildcards -- "${want[@]}"
echo "${want[*]}"
"""
ETC_RESTORE_WAIT = 900   # seconds: the image is read three times


def restore_etc(node, archive, root, who, stage, log):
    """ETC_RESTORE on <node> for the stopped container <who> (its name, for messages): <archive>, the image file it
    was made from (a path on that node), over its root filesystem <root>. BuildFailed (<stage>) if it fails."""
    userns = shlex.join([pve.tool(node, pve.LXC_USERNSEXEC), *ID_MAP, "--"])
    script = ETC_RESTORE.replace("@ZSTD@", shlex.quote(pve.tool(node, pve.ZSTD))).replace("@USERNS@", userns)
    try:
        out = pve.run_on(node, ["bash", "-c", script, "bash", archive, root], ETC_RESTORE_WAIT)
    except subprocess.CalledProcessError as e:
        raise BuildFailed(stage, "create", f"{who}: the image's cron and shadow files not written back: exit "
                          f"{e.returncode}: "
                          + common.tail(e.stderr or e.stdout or "", 3)) from None
    except subprocess.TimeoutExpired:
        raise BuildFailed(stage, "create", f"{who}: the image's cron and shadow files not written back: timed "
                          "out") from None
    if "shadow left" in out.splitlines():
        log.line(f"{who}: root's entry in the image's /etc/shadow isn't `*`: that file stays as pct create wrote it")
        out = out.replace("shadow left\n", "", 1)
    out = out.strip()
    log.line(f"{who}: the image's cron and shadow files written back over pct create's ({out})" if out else
             f"{who}: no cron or shadow files written back")


def stdout_cut(inst):
    """Whether the guest agent cut <inst>'s last exec() stdout (Instance.exec's cut): a caller that parses the stdout
    refuses it. A container's exec fails over its own limit instead (common.run_capped), so never has a cut."""
    cut = getattr(inst, "cut", ())
    return isinstance(cut, tuple) and "stdout" in cut   # an object without exec's cut (a test's stand-in): none


def secret_write(path, q=""):
    """The guest's /bin/sh command that writes its stdin to the secret <path>, 0600: its directory (guest.secrets_dir,
    or the test instance's test_secrets_dir) 0700 if it's new, and every missing directory above it (guest.config_dir,
    or test_secrets_dir's parent) 0755. Under umask 077 alone, `mkdir -p` made every missing directory 0700,
    guest.config_dir too, so a template's `files` (0644) under it could be read by root only. A directory that's
    already there keeps its mode. <q> quotes each path: "'" where the command isn't already inside single quotes.
    Paths are GUEST_PATH (checked)."""
    d = os.path.dirname(path)
    return (f"umask 022 && mkdir -p {q}{os.path.dirname(d)}{q} && umask 077 && mkdir -p {q}{d}{q} && "
            f"cat > {q}{path}{q}")


def ct_exec_args(vmid, shell="bash"):
    """`pct exec`'s arguments for Container.exec and CtGuest.exec: a script on stdin into a file, run from there with
    stdin from /dev/null, in pct exec's empty environment with PATH and HOME set. <shell>: bash, or sh (/bin/sh: a
    family's bootstrap, Container.exec's)."""
    wrapper = f'f=$(mktemp) && cat > "$f" && {shell} "$f" </dev/null; rc=$?; rm -f "$f"; exit $rc'
    return ["exec", str(vmid), "--", "/usr/bin/env", f"PATH={CT_PATH}", "HOME=/root", "LANG=C.UTF-8", f"/bin/{shell}",
            "-c", wrapper]


class Container(Instance):
    """A build or test container on <node>, driven by `pct exec` (the container's guest agent: no SSH, no address).
    Unprivileged with nesting; no HA, replication or backup."""

    def config(self):
        return pve.pvesh_json("get", f"/nodes/{self.node}/lxc/{self.vmid}/config")

    def create(self, source, infra, disk_gib_want, image=False, bootstrap=""):
        """<image>: <source> is our image, a path on the node (the test container), whose cron and shadow files are
        written back over pct create's before the first start (restore_etc). <bootstrap>: as Instance.create's, run
        before the readiness check, which is bash's."""
        net = infra["network"]
        create_guest(f"CT {self.vmid}", self.node, [
             pve.PCT, "create", str(self.vmid), source, "--hostname", self.name, "--tags", TAG,
             "--unprivileged", "1", "--features", "nesting=1",
             "--memory", str(infra["memoryMiB"]), "--cores", str(infra["cores"]),
             "--rootfs", f"{DISK_STORAGE}:{disk_gib_want}",
             "--net0", f"name=eth0,bridge={net['bridge']},ip=dhcp" + (f",tag={net['vlan']}" if net["vlan"] else ""),
             "--onboot", "0", *self.note()], CREATE_LIMIT)
        if image:
            restore_etc(self.node, source, self.run([pve.PVESM, "path", self.disk()]).strip(), self.name, "test",
                        self.log)
        self.run([pve.PCT, "start", str(self.vmid)], timeout=120)
        self.log.line(f"{self.name}: CT {self.vmid} created from {source}, started")
        self.run_bootstrap(bootstrap)
        self.wait_ready()

    def wait_ready(self):
        code, out, err = self.exec(CT_READY, READY_WAIT + 120)
        if code != 0:
            raise BuildFailed("boot", self.name, "not up with a default route: "
                              + ("timed out" if code is None else common.tail(err or out, 3)))
        self.log.line(f"{self.name}: up")

    def exec(self, script, timeout, step="exec", shell="bash"):
        """Run a bash script as root inside; returns (exit code or None if it ran out of time, stdout, stderr).
        <shell> as Instance.exec's. Out of time, pct exec is killed here but the script may go on inside, as
        Instance.exec says.
        The script goes in on stdin into a file and runs from there with stdin from /dev/null, as through the agent.
        pct exec starts with an empty environment: PATH and HOME are set here."""
        argv = [pve.PCT, *ct_exec_args(self.vmid, shell)]
        if self.node != pve.here():
            argv = pve.node_ssh(self.node, f"root@{self.node}", shlex.join(["pct", *argv[1:]]))
        try:
            p = common.run_capped(argv, script, timeout)   # the container's output: bounded
        except subprocess.TimeoutExpired as e:
            dec = lambda x: x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "")
            return None, dec(e.stdout), dec(e.stderr)
        return p.returncode, p.stdout, p.stderr

    def read_chunk(self):
        """pct exec's stdout is a pipe, bounded only by common.run_capped: half of OUTPUT_MAX per call (two thirds as
        base64), so a container's exec_large output (at most OUTPUT_MAX) comes back in one or two calls."""
        return common.OUTPUT_MAX // 2

    def disk(self):
        return self.config()["rootfs"].split(",", 1)[0]

    def write_file(self, path, content, stage="refresh", public=False):
        """A test secret into the running container, on stdin (never an argument), written 0600 by the container.
        Paths are GUEST_PATH (checked), safe inside the single quotes."""
        write = secret_write(path, "'")
        try:
            self.run([pve.PCT, "exec", str(self.vmid), "--", "/bin/sh", "-c", write], timeout=120, input=content)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            raise BuildFailed(stage, "secrets", f"{os.path.basename(path)} not written ({type(e).__name__})") \
                from None

    def reboot(self):
        self.run([pve.PCT, "reboot", str(self.vmid), "--timeout", str(SHUTDOWN_TIMEOUT)], timeout=SHUTDOWN_TIMEOUT + 60)
        self.wait_ready()

    def shutdown(self):
        self.run([pve.PCT, "shutdown", str(self.vmid), "--timeout", str(SHUTDOWN_TIMEOUT)],
                 timeout=SHUTDOWN_TIMEOUT + 60)
        st = pve.pvesh_json("get", f"/nodes/{self.node}/lxc/{self.vmid}/status/current")
        if st.get("status") != "stopped":
            raise BuildFailed("build", "shutdown", f"{self.name} still {st.get('status')} after shutdown")

    def export(self, out_file):
        """The stopped container's root filesystem as a .tar.zst at <out_file>, read as its mapped root so the
        host's 100000 is 0 in the tarball, as in Proxmox's own templates. Sockets are skipped by tar (recreated at
        start). Nothing in the container's tree is changed from the node: the seal kept the shutdown from logging. A
        /var or /var/log that isn't a plain directory isn't what the seal left, so the export refuses it; tar itself
        never follows a symlink (no -h)."""
        if pve.pvesh_json("get", f"/nodes/{self.node}/storage/{DISK_STORAGE}/status").get("type") != "zfspool":
            raise BuildFailed("build", "export",
                              f"{DISK_STORAGE} isn't a zfspool; the export reads the subvol directly")
        root = self.run([pve.PVESM, "path", self.disk()]).strip()
        try:   # on the container's node; -m as os.path.realpath: the path needn't exist
            self.run(["test", "-d", root])
            real, log_dir = self.run(["realpath", "-m", root, root + "/var/log"]).split("\n")[:2]
        except (subprocess.CalledProcessError, ValueError):
            raise BuildFailed("build", "export", f"{root} not there after shutdown") from None
        if log_dir != real + "/var/log":
            raise BuildFailed("build", "export", "/var/log in the container isn't a directory of its own (a symlink "
                              "out of its tree?); not exported")
        mapped = [pve.tool(self.node, pve.LXC_USERNSEXEC), *ID_MAP, "--"]
        tar = mapped + ["tar", "-C", root, "--one-file-system", "--numeric-owner", "--xattrs", "--acls",
                        "-cpf", "-", "."]
        zstd = [pve.tool(self.node, pve.ZSTD), "-19", "-T0", "-q", "-c"]
        self.run(["bash", "-c", f"set -o pipefail; {shlex.join(tar)} | {shlex.join(zstd)}"
                  f" > {shlex.quote(out_file + '.part')}"], timeout=1800)
        self.run(["mv", "-f", out_file + ".part", out_file])

    def destroy(self):
        destroy_ct(self.node, self.vmid, self.log, self.made_by)


def disk_gib(spec):
    """size=<n><K|M|G|T> from a disk's config line, in GiB (0 if it has none)."""
    m = re.search(r"(?:^|,)size=([0-9.]+)([KMGT])", spec)
    return float(m.group(1)) * {"K": 2**-20, "M": 2**-10, "G": 1, "T": 1024}[m.group(2)] if m else 0


SSH_LOST = re.compile(r"client_loop:|closed by remote host|[Rr]ead from remote host|[Ww]rite to remote host|"
                      r"packet_write|Timeout, server .* not responding")   # a connection that was up, and dropped


def create_guest(what, node, argv, timeout):
    """`qm create`, `pct create` or the API's create (<argv>) of <what> ("VM 9000"), its disk imported or its image
    extracted, on <node> itself; its stdout.

    Proxmox does the import in a task, a process with a session of its own that holds the VM's config lock, and qm or
    pvesh, run from a command line, waits for it. Killed, as subprocess.run's own time limit does, they leave it
    behind: its next progress line then ends the task (SIGPIPE) but not its qemu-img, which no task stop reaches any
    more. So coreutils' `timeout` sends them a TERM at <timeout> seconds, which they pass on to their own task and no
    other. The task then kills its qemu-img, frees the disk, removes the VM's config and ends, and so do they (read in
    pve-common 9.2.16, RESTEnvironment.pm's fork_worker, and qemu-server 9.2.26, API2/Qemu.pm). On another node that
    takes a command run there: here pvesh is only an ssh to that node's. --foreground: the TERM is sent once.
    A container's is the same with pct and tar (pve-container 6.1.30, API2/LXC.pm): left behind, tar runs to its end,
    and the root filesystem stays mounted on the node; told to end, the task unmounts and frees it.

    A systemd stop waits for the create's end (recovery.stop_deferred), within the units' stop limit
    (PUT_BACK_WORST): raised at once it would kill only the timeout, or the ssh, here. Raises CalledProcessError,
    TimeoutExpired once the task has ended at the limit (the guest is there if it had just finished), or RuntimeError
    if it isn't known to have ended. An ssh that dropped is a CalledProcessError whose stderr says that too."""
    cmd = ["timeout", "--foreground", "-k", str(CREATE_ABORT_WAIT), str(timeout), pve.tool(node, argv[0]), *argv[1:]]
    running = "its task, or that task's qemu-img or tar, may still run there"
    lost = RuntimeError(f"{what}'s create on {node} passed its {timeout} s, and wasn't seen to end within "
                        f"{CREATE_ABORT_WAIT} s of being told to: {running}")
    with recovery.stop_deferred():
        try:   # input: no terminal, which the task would take over
            return pve.run_on(node, cmd, timeout + CREATE_ABORT_WAIT + 30, input="")
        except subprocess.TimeoutExpired:   # no answer from the node
            raise lost from None
        except subprocess.CalledProcessError as e:
            if e.returncode == 124:
                raise subprocess.TimeoutExpired(argv[:3], timeout) from None
            if e.returncode == 137:   # timeout's KILL, of qm, pct or pvesh alone
                raise lost from None
            if e.returncode == 255 and node != pve.here() and SSH_LOST.search(e.stderr or ""):   # 255: qm's own too
                e.stderr = f"{e.stderr.strip()}\nThe connection to {node} dropped during {what}'s create: {running}"
            raise


def check_ours(what, cfg, made_by):
    """Raises NotOurs (OtherName for its name) unless <what> ("VM 9000"), whose config <cfg> has just been read, is
    tagged TAG, named as our instances are (a clone made by hand has their tags and note, but another name) and its note
    names <made_by>, the owner token it had when it was made or judged a leftover (None: no owner). Another build, or
    anyone, may have made a new guest with that VMID since."""
    if TAG not in str(cfg.get("tags", "")).split(";"):
        raise NotOurs(f"{what} isn't tagged {TAG}; not destroying it")
    name = str(cfg.get("name") or cfg.get("hostname") or "")   # a VM's, a container's
    if not name.startswith(config.INSTANCE_PREFIX + "-"):
        raise OtherName(f"{what} is named {name or 'nothing'}, not {config.INSTANCE_PREFIX}-…; not destroying "
                        "it")
    got = owner.owner_in_note(cfg.get("description"))
    if got != made_by:
        raise NotOurs(f"{what} has another owner ({got or 'none'}, not {made_by or 'none'}); not destroying it")


def destroy_vm(node, vmid, log, made_by=None):
    """Stop and destroy one of our instances: only a VM with our tag and the owner <made_by> (check_ours: read here,
    not assumed)."""
    check_ours(f"VM {vmid}", pve.pvesh_json("get", f"/nodes/{node}/qemu/{vmid}/config"), made_by)
    try:
        pve.run_on(node, [pve.QM, "stop", str(vmid), "--skiplock", "1"], timeout=120)
    except subprocess.CalledProcessError:
        pass   # already stopped
    pve.run_on(node, [pve.QM, "destroy", str(vmid), "--purge", "1", "--destroy-unreferenced-disks", "1",
                      "--skiplock", "1"], timeout=300)   # a leftover killed mid-import can still hold its lock
    log.line(f"VM {vmid} destroyed")


def destroy_ct(node, vmid, log, made_by=None):
    """Stop and destroy one of our containers: only one with our tag and the owner <made_by> (check_ours)."""
    check_ours(f"CT {vmid}", pve.pvesh_json("get", f"/nodes/{node}/lxc/{vmid}/config"), made_by)
    for argv in ([pve.PCT, "stop", str(vmid), "--skiplock", "1"],   # already stopped: fine
                 [pve.PCT, "unlock", str(vmid)]):   # pct destroy has no --skiplock: a create cut off leaves its lock
        try:
            pve.run_on(node, argv, timeout=120)
        except subprocess.CalledProcessError:
            pass
    pve.run_on(node, [pve.PCT, "destroy", str(vmid), "--purge", "1", "--destroy-unreferenced-disks", "1"], timeout=300)
    log.line(f"CT {vmid} destroyed")


def our_instances(node, infra, kind="qemu"):
    """VMIDs in the build range on <node> that carry TAG (VMs, or containers with kind lxc): a
    running build's, or left by one that was cut off (cleanup.sweep_instances tells which)."""
    a, b = infra["vmidRange"]
    out = []
    for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"):
        if g.get("type") == kind and g.get("node") == node and a <= int(g.get("vmid", 0)) <= b \
                and TAG in str(g.get("tags", "")).split(";"):
            out.append(int(g["vmid"]))
    return sorted(out)


def half_made(node, infra, kind):
    """VMIDs in the build range on <node> whose guest is still being created, or was when that was cut off: Proxmox
    first writes a config with `lock: create` and its own `meta` line (`rtime`, `uid`), and the tags, name and note only
    once its disks are there. So it can't be told whose it is."""
    a, b = infra["vmidRange"]
    out = []
    for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"):
        if g.get("type") == kind and g.get("node") == node and a <= int(g.get("vmid", 0)) <= b \
                and TAG not in str(g.get("tags", "")).split(";"):
            try:
                cfg = pve.pvesh_json("get", f"/nodes/{node}/{kind}/{g['vmid']}/config")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):   # gone meanwhile
                continue
            if cfg.get("lock") == "create" and TAG not in str(cfg.get("tags", "")).split(";"):
                out.append(int(g["vmid"]))
    return sorted(out)


def free_vmid(infra, taken=()):
    """The lowest VMID of <infra>'s range that no guest on any node has, nor <taken> (other builds' reservations)."""
    a, b = infra["vmidRange"]
    used = {int(g["vmid"]) for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm") if "vmid" in g}
    for v in range(a, b + 1):
        if v not in used and v not in taken:
            return v
    raise BuildFailed("setup", "vmid", f"no free VMID in {a}-{b}")


# Last: recovery, and what it imports, uses this module's names (guest.Guest is an Instance) as it's imported.
from pvebakery import recovery
