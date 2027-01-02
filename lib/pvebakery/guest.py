"""pvebakery.guest: a launch template's guest: Guest (a VM) and CtGuest (a container), made
from an image, health-checked, swapped, rolled back.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import json
import os
import re
import shlex
import subprocess
import time

from pvebakery import common, config, configdrift, instance, launch, pipeline, pve, schema, secretsrc, sshkeys


# ---- launch templates and instance refresh --------------------------------------------------------------------
# A launch template is everything about a guest that isn't in its image. A refresh puts the newest image of its
# recipe (or the template's `pin`) into the guest, through the cluster API on the guest's node:
#   two-slots      two VMIDs used in turn: the idle slot is made from the image, health-checked, then the old one
#                  is shut down and kept stopped for rollback. No downtime. With a key read back (`readBack`), the
#                  old one is shut down only after the hooks.after_readback command has run and the new slot's
#                  handoverCheck passes. With a `dataVolume`, the new slot passes its baked check without it, then
#                  the volume is moved over from the stopped old slot (twoslots.handover_data): down for both slots'
#                  shutdowns, the move (a few seconds, docs/tree.md) and the new slot's boot and health check.
#   same-identity  one VMID, MAC, address and data volume for good: shut down, the root disk swapped for one from
#                  the image (the old one stays attached as unused for rollback), started, health-checked; a failed
#                  check swaps the old disk back. About a minute's downtime.
#   warm-pool      one row per worker, each made from the image and snapshotted `clean`, for a dispatcher to use.
#   template       per node, two VMIDs used in turn, each a Proxmox template made from the image and never started,
#                  for something on that node to linked-clone (a CI pool's VM slots); the older one is destroyed
#                  once no linked clone uses it, tried again by every refresh until Proxmox lets it go.
# HA and replication come from the template (`ha`, `replicate`): set when a guest becomes active, and brought in line
# for an up-to-date guest on every refresh (activate()).

GUESTS = config.env("GUESTS", "")   # state file; default CLUSTER_LIB/guests.json, read at call time
GUEST_TAG = config.CFG["naming.tags.guest"]
TEMPLATE_TAG = config.CFG["naming.tags.template"]   # a template VM's, with its launch template's name (never GUEST_TAG)
REPLICATE_SCHEDULE = config.CFG["refresh.replicate_schedule"]   # how often a replicated guest's disks are copied
SECRETS_DIR = config.CFG["secrets.dir"]
GUEST_SECRETS = config.CFG["guest.secrets_dir"]   # where a guest finds its secrets (root only)
HEALTH_TRIES, HEALTH_WAIT = 12, 10       # a new guest's health check: 12 tries, each up to 60 s + 10 s: ~14 min
# A two-slots swap with a key read back: the hooks.after_readback command runs before the old slot stops, retried
# while it exits 75 (whatever it runs is busy, say the run that started this refresh holds its lock) for
# APPLY_WAIT; then the template's handoverCheck runs in the new slot every HANDOVER_POLL s for up to HANDOVER_WAIT.
APPLY_WAIT, APPLY_RUN = 1800, 1800       # the lock wait; the command itself, at most (minutes normally)
HANDOVER_WAIT, HANDOVER_POLL = 900, 20
HANDOVER_EXEC = 240   # one check, which may ask a slow outside service
DATA_DEV = "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1"
# The journal export hook (hooks.export_journal), on the disk's node: it copies a guest's journal from a disk the
# refresh is about to delete; hooks.prune_journals prunes old exports (the lifecycle, in distribute).
JOURNAL_EXPORT = tuple(config.CFG["hooks.export_journal"] or ())   # hooks.export_journal; empty: not exported
JOURNAL_PRUNE = tuple(config.CFG["hooks.prune_journals"] or ())     # hooks.prune_journals; empty: not pruned
AFTER_READBACK = tuple(config.CFG["hooks.after_readback"] or ())   # hooks.after_readback; empty: no re-apply
JOURNAL_WAIT = 600 + 900 + 120   # its wait for replication's lock, its appliance's limit, and some slack
# A destroy waits this long for Proxmox to remove the guest's replicas: deleting a job only marks
# it, the source node's pvesr removes the target's copies and then the job, and `destroy --purge` drops a marked job
# outright, so destroying first leaves the copies on every target for good.
REPLICA_DROP_WAIT, REPLICA_DROP_POLL = 300, 5
NOTE_PREFIX = config.CFG["naming.note_prefix"]   # the guest notes' "<NOTE_PREFIX>-image: …" and "<NOTE_PREFIX>-rollback: …"
NOTE_IMAGE = re.compile(re.escape(NOTE_PREFIX) + r"-image: (" + re.escape(config.IMAGE_PREFIX) + r"-[a-z0-9][a-z0-9.-]*)")
# A launch template's `githubRunner`: the node-side GitHub App helper, /usr/local/lib/<app>/github-app.sh
# (`registration-token`, `status`), installed on the runner, which is the node running refreshes. The App key
# stays on the node, in /etc/pve/priv.
RUNNER_LIB = config.env("RUNNER_LIB", "/usr/local/lib")
ONLINE_TRIES, ONLINE_WAIT = 12, 5        # up to a minute for GitHub to see a registered runner online


def guests_path():
    return GUESTS or os.path.join(config.CLUSTER_LIB, "guests.json")


# What says where a storage keeps its volumes: two storage IDs with the same ones show the same volumes
STORAGE_PLACE = ("type", "pool", "path", "vgname", "thinpool", "server", "export", "share", "subdir", "monhost",
                 "namespace", "portal", "target", "datastore", "volume")
CREATED = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\n?")


def created_text(out):
    """When a data volume was made, from its marker's text <out>. The guest can write anything there, so only a time
    as mount_data writes it goes into the log."""
    return f"(created {out.strip()})" if CREATED.fullmatch(out or "") else "(created: its marker doesn't say)"


class Guest(instance.Instance):
    """A guest made from a launch template, on its own node, driven through the cluster API."""

    kind, word, sid_prefix = "qemu", "VM", "vm"   # CtGuest: lxc, CT, ct

    def __init__(self, lt, vmid, log):
        super().__init__(lt["node"], vmid, f"{lt.get('guestName') or lt['name']}-{vmid}", log)
        self.lt = lt
        self.registered = False   # register_runner() ran: a rollback must register the old disk's runner again
        # {name: value} of the template's secrets, read up front (secretsrc.read_secrets) before anything about the
        # guest changed; None: read when first needed (secret_values).
        self.values = None

    def api(self, sub=""):
        """This guest's path in the cluster API, on the node it's on."""
        return f"/nodes/{self.node}/{self.kind}/{self.vmid}{sub}"

    def config(self):
        return pve.pvesh_json("get", self.api("/config"))

    def tags(self):
        if self.lt["refresh"] == "template":   # not GUEST_TAG: an audit of running guests reads only guests
            return f"{TEMPLATE_TAG};{self.lt['name']}"
        return f"{GUEST_TAG};lt-{self.lt['name']}"

    def exists(self):
        return any(int(g.get("vmid", 0)) == self.vmid for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm"))

    def status(self):
        return pve.pvesh_json("get", self.api("/status/current")).get("status")

    def ours(self):
        return set(self.tags().split(";")) <= set(str(self.config().get("tags", "")).split(";"))

    def net(self):
        n = self.lt["network"]
        mac = n["macs"][self.lt["vmids"].index(self.vmid)] if n.get("macs") else n.get("mac")
        s = "virtio" + (f"={mac}" if mac else "") + f",bridge={n['bridge']}"
        return s + (f",tag={n['vlan']}" if n["vlan"] else "")

    def ipconfig(self):
        n = self.lt["network"]
        if n["address"] == "dhcp":
            return "ip=dhcp"
        return f"ip={n['address']}" + (f",gw={n['gateway']}" if n.get("gateway") else "")

    def cpu_units(self):
        """The create's argument for the template's CPU weight: none without one (Proxmox's default)."""
        return ("--cpuunits", str(self.lt["cpuUnits"])) if "cpuUnits" in self.lt else ()

    def create_from(self, image_file, want_gib, onboot=False):
        launch.check_image(self.node, image_file)
        pve.run_task(self.node, ("create", f"/nodes/{self.node}/qemu", "--vmid", str(self.vmid), "--name", self.name,
                 "--tags", self.tags(), "--memory", str(self.lt["memoryMiB"]), "--cores", str(self.lt["cores"]),
                 *self.cpu_units(),
                 "--cpu", "host", "--ostype", "l26", "--scsihw", "virtio-scsi-single",
                 "--scsi0", f"{instance.DISK_STORAGE}:0,import-from={config.STORAGE}:import/{image_file},discard=on",
                 "--ide2", f"{instance.DISK_STORAGE}:cloudinit", "--boot", "order=scsi0", "--serial0", "socket",
                 "--vga", "serial0", "--agent", "enabled=1", "--net0", self.net(), "--ipconfig0", self.ipconfig(),
                 "--ciupgrade", "0", "--onboot", "1" if onboot else "0", "--description",
                 launch.image_note(image_file)), instance.CREATE_LIMIT,
                 call=lambda *a, timeout: instance.create_guest(f"VM {self.vmid}", self.node, [config.PVESH, *a],
                                                                timeout))
        self.grow(want_gib)

    def grow(self, want_gib):
        if instance.disk_gib(self.config()["scsi0"]) < want_gib:
            pve.api_task(self.node, "set", f"/nodes/{self.node}/qemu/{self.vmid}/resize", "--disk", "scsi0",
                     "--size", f"{want_gib}G")

    def start(self):
        pve.api_task(self.node, "create", f"/nodes/{self.node}/qemu/{self.vmid}/status/start")
        self.wait_agent()

    def onboot(self, on):
        """Only the active guest starts with its node: a retired slot kept for rollback must not come back up
        beside the new one after a reboot, and a new guest isn't started at boot until activate() (after its health
        check), so a reboot mid-refresh doesn't start a half-made one. Written only when it
        differs (absent is 0, as Proxmox reads it), so an up-to-date guest's config isn't rewritten on every apply."""
        want = "1" if on else "0"
        if str(self.config().get("onboot", 0)) != want:
            pve.pvesh("set", self.api("/config"), "--onboot", want)

    def retire(self):
        """Out of HA first (HA would start it again), then down, then its replicas dropped: a rollback copy stays
        only on the node it ran on (after an HA move, not the template's node). A `haRule` it's the only member of
        stays, for the slot that is active next."""
        self.ha(False, keep_rule=True)
        self.onboot(False)
        self.stop()
        self.replicate(False)

    def ha(self, on, keep_rule=False):
        """HA resource vm:<vmid> (a container's ct:<vmid>), requested state started, as the installers add their
        containers. Off: out of the template's `haRule` first (ha_rule), so a retired or destroyed guest, a two-slots
        template's old slot above all, never stays a member of it. A leave that fails is only
        logged: the HA resource is still deleted, and Proxmox's purge on that delete takes it out of the rule anyway,
        so a failed leave never keeps a retired or parked guest in HA. That purge deletes a rule left without members:
        with <keep_rule>, a rule this guest is the only member of is kept (`purge` 0), still naming it, until the
        template's next active slot replaces it there (ha_rule). A data volume's handover needs that: its old slot
        leaves HA before the new one is in. So with a data volume, a leave that fails keeps the rule too: this guest
        may be its only member, and the slot that joins next takes its place either way."""
        sid, alone = f"{self.sid_prefix}:{self.vmid}", False
        if not on and self.lt.get("haRule"):
            try:
                alone = self.ha_rule(False)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as e:
                alone = keep_rule and bool(self.lt.get("dataVolume"))   # it may be: not known
                self.log.line(f"{self.name}: not taken out of HA rule {self.lt['haRule']} ({type(e).__name__}); "
                              + ("the next active slot takes its place" if alone
                                 else "Proxmox's purge does it as it leaves HA"))
        have = any(r.get("sid") == sid for r in pve.pvesh_json("get", "/cluster/ha/resources"))
        if on and not have:
            pve.pvesh("create", "/cluster/ha/resources", "--sid", sid, "--state", "started", "--max_restart", "1",
                  "--max_relocate", "1", "--comment", f"{self.lt['name']} ({config.LOG_PREFIX} refresh)")
            self.log.line(f"{self.name}: in HA")
        elif not on and have:
            path = f"/cluster/ha/resources/{sid}"
            try:
                pve.pvesh("delete", path, *(("--purge", "0") if keep_rule and alone else ()))
            except subprocess.CalledProcessError as e:
                # pve-ha-manager before 5.0.7 has no `purge`, and leaves the rules alone
                if not (keep_rule and alone and "purge" in str(e.stderr)):
                    raise
                pve.pvesh("delete", path)
            self.log.line(f"{self.name}: out of HA")

    def ha_keep_running(self):
        """This guest runs, but HA may still be stopping it: a run killed while it waited in stop() leaves HA's
        requested state `stopped`, and HA then finishes the shutdown and leaves it down. Set to `started` if so: HA
        starts it again even once a shutdown under way is done. Returns whether it was set. Not seen: a stop HA's
        manager has queued but not taken up yet (its state is still `started`; normally a few seconds), and, for a
        guest not in HA, a shutdown still running."""
        sid = f"{self.sid_prefix}:{self.vmid}"
        if not any(r.get("sid") == sid and r.get("state") == "stopped"
                   for r in pve.pvesh_json("get", "/cluster/ha/resources")):
            return False
        pve.pvesh("set", f"/cluster/ha/resources/{sid}", "--state", "started")
        self.log.line(f"{self.name}: HA had been asked to stop it; asked to keep it started")
        return True

    def replicate(self, on):
        """A replication job to every other cluster node (local ZFS, every REPLICATE_SCHEDULE), so HA can start it
        anywhere; off: its jobs deleted (Proxmox removes the replicas)."""
        jobs = [j for j in pve.pvesh_json("get", "/cluster/replication") if str(j.get("guest")) == str(self.vmid)]
        if not on:
            for j in jobs:
                if j.get("remove_job"):   # deleted already, its removal still to run
                    continue
                pve.pvesh("delete", f"/cluster/replication/{j['id']}")
                self.log.line(f"{self.name}: replication {j['id']} deleted")
            return
        have = {j.get("target") for j in jobs}
        used = {j["id"] for j in jobs}
        nodes, _ = pve.online_nodes()
        for n in nodes:
            if n == self.node or n in have:
                continue
            k = 0
            while f"{self.vmid}-{k}" in used:
                k += 1
            used.add(f"{self.vmid}-{k}")
            pve.pvesh("create", "/cluster/replication", "--id", f"{self.vmid}-{k}", "--type", "local", "--target", n,
                  "--schedule", REPLICATE_SCHEDULE, "--comment", f"{self.lt['name']} ({config.LOG_PREFIX} refresh)")
            self.log.line(f"{self.name}: replication {self.vmid}-{k} -> {n}")

    def activate(self, rule_required=True):
        """The guest is the template's now: started at boot, replicated and in HA exactly as the template asks
        (what it no longer asks for is removed: HA before replication, as HA needs the replicas). An `onDemand`
        guest is never started at boot: it runs only when a refresh by name starts it, until it's stopped.
        <rule_required> False (a put-back): a `haRule` it can't join is only logged."""
        self.onboot(not self.lt.get("onDemand"))
        if self.lt.get("replicate"):
            self.replicate(True)
        if self.lt.get("ha"):
            self.ha(True)
            if self.lt.get("haRule"):
                try:
                    self.ha_rule()
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as e:
                    if rule_required:
                        raise
                    self.log.line(f"{self.name}: not in HA rule {self.lt['haRule']} ({type(e).__name__}); the next "
                                  "run tries")
        else:
            self.ha(False)
        if not self.lt.get("replicate"):
            self.replicate(False)

    def ha_rule(self, on=True):
        """The template's `haRule` (a node-affinity rule, Proxmox config made by hand) lists this guest's
        HA resource (on) or doesn't (off), written with the rule's digest so a change made meanwhile isn't
        overwritten, and only when it differs. On: a missing rule fails. Off: a missing rule, or one this guest isn't
        in, is nothing to do; nor is a rule this guest is the only member of, which can't be left empty: that returns
        True, and ha() then has Proxmox keep or purge the rule. Two-slots: the new slot joins as activate() puts it in
        HA, the old one leaves as retire() takes it out, so the rule names the active slot (both for the minutes of a
        swap; an only member stays named until the next slot joins). A join drops the template's
        other slot if it's still named but out of HA: Proxmox refuses a write that names a guest not in HA."""
        sid, name = f"{self.sid_prefix}:{self.vmid}", self.lt["haRule"]
        if on:
            rule = pve.pvesh_json("get", f"/cluster/ha/rules/{name}")
        else:
            rule = next((r for r in pve.pvesh_json("get", "/cluster/ha/rules") if r.get("rule") == name), None)
            if rule is None:
                return False
        have = [r for r in str(rule.get("resources", "")).split(",") if r]
        if (sid in have) == on:
            return False
        if not on and have == [sid]:
            self.log.line(f"{self.name}: {sid} is HA rule {name}'s only member")
            return True
        if on:
            slots = {f"{self.sid_prefix}:{v}" for v in self.lt.get("vmids") or ()}
            if slots & set(have):
                slots -= {r.get("sid") for r in pve.pvesh_json("get", "/cluster/ha/resources")}
            members = [r for r in have if r not in slots] + [sid]
        else:
            members = [r for r in have if r != sid]
        args = ["set", f"/cluster/ha/rules/{name}", "--type", rule["type"], "--resources", ",".join(members)]
        if rule.get("digest"):
            args += ["--digest", rule["digest"]]
        pve.pvesh(*args)
        self.log.line(f"{self.name}: {sid} {'in' if on else 'out of'} HA rule {name}")
        return False

    def stop(self, force=True):
        """A clean shutdown, forced after SHUTDOWN_TIMEOUT unless force=False (then a guest still up fails it)."""
        if not self.ours():
            raise RuntimeError(f"{self.word} {self.vmid} isn't tagged {self.tags()}; not stopping it")
        if self.status() == "running":
            pve.api_task(self.node, "create", self.api("/status/shutdown"),
                     "--timeout", str(instance.SHUTDOWN_TIMEOUT), "--forceStop", "1" if force else "0",
                     timeout=instance.SHUTDOWN_TIMEOUT + 60)
        # For an HA-managed guest the call only asks HA to stop it and returns: wait until it is down, so a disk
        # swap never meets a running VM.
        end = time.monotonic() + instance.SHUTDOWN_TIMEOUT + 60
        while self.status() != "stopped":
            if time.monotonic() > end:
                raise instance.BuildFailed("refresh", "shutdown", f"{self.name} still {self.status()} after shutdown")
            time.sleep(5)

    def wait_agent(self):
        end = time.monotonic() + instance.AGENT_WAIT
        while True:
            try:
                pve.pvesh("create", f"/nodes/{self.node}/qemu/{self.vmid}/agent/ping", timeout=30)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if time.monotonic() > end:
                    raise instance.BuildFailed("refresh", "boot", f"{self.name}: guest agent not answering after "
                                      f"{instance.AGENT_WAIT} s") from None
                self.follow()   # HA's failback may have moved it as it started
                time.sleep(5)

    def follow(self):
        """Where HA has this guest now. A failback (its node back, or out of maintenance mode) can move it in the
        middle of a refresh: every start asks again while it waits for the agent (a same-identity
        swap, a two-slot guest's new slot, a first creation alike: nothing changes unless it really moved), and a
        same-identity swap also after the disk swap and before a put-back. Left as it was when the cluster can't tell
        (a failed lookup, an offline node): the next call then fails on the old node, loudly, as before."""
        try:
            where = launch.guest_node(self.vmid)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
            return
        if where and where != self.node:
            self.log.line(f"{self.name}: HA moved it to {where} (from {self.node}) during the refresh; followed")
            self.node = where

    def drop_replicas(self):
        """Its replication jobs deleted and gone, with them its copies on every target: pvesr on its node is asked
        to run them now (POST /nodes/<node>/replication/<id>/schedule_now, as `pvesr schedule-now`) and is waited
        for. One still there after REPLICA_DROP_WAIT (a target offline) fails it: a destroy then would leave the
        copies behind for good (`--purge` drops a marked job without its clean-up)."""
        self.replicate(False)
        def mine():
            return [j["id"] for j in pve.pvesh_json("get", "/cluster/replication") if str(j.get("guest")) == str(self.vmid)]
        left = mine()
        for j in left:   # only sooner: pvescheduler runs them within a minute anyway, so a refusal is just logged
            try:
                pve.pvesh("create", f"/nodes/{self.node}/replication/{j}/schedule_now")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                self.log.line(f"{self.name}: replication {j} not run now ({type(e).__name__}); waiting for pvesr")
        end = time.monotonic() + REPLICA_DROP_WAIT
        while left:
            if time.monotonic() > end:
                raise instance.BuildFailed("refresh", "replicas", f"{self.name}: replication {' '.join(left)} not removed "
                                  f"after {REPLICA_DROP_WAIT} s (a target offline?); not destroying it")
            time.sleep(REPLICA_DROP_POLL)
            left = mine()
        self.log.line(f"{self.name}: replicas removed")

    def unreferenced(self):
        """The volumes named for this guest that a destroy would take although its config names none of them: Proxmox's
        --destroy-unreferenced-disks frees each one with its VMID on every storage of its node that holds guests'
        disks (images; a container's rootdir). Its own, which aren't listed: what its config names, now or pending, or
        a snapshot's does (root disk, cloud-init drive, data volume, an unusedN, an EFI or TPM disk, a saved state),
        also seen through a second storage ID on the same pool or directory. Replicas on other nodes aren't touched by
        a destroy here (drop_replicas has them deleted). A storage that isn't active is a log line."""
        cfgs = [self.config(), pve.pvesh_json("get", self.api("/config"), "--current", "1")]
        cfgs += [pve.pvesh_json("get", self.api(f"/snapshot/{s['name']}/config"))
                 for s in pve.pvesh_json("get", self.api("/snapshot")) if s.get("name") not in (None, "current")]
        named = {re.sub(r"^(file|volume)=", "", str(v).split(",", 1)[0]) for c in cfgs for v in c.values()}
        content, left = "images" if self.kind == "qemu" else "rootdir", []
        for s in pve.pvesh_json("get", f"/nodes/{self.node}/storage", "--content", content, "--enabled", "1"):
            if not s.get("active", 1):
                self.log.line(f"{self.name}: storage {s['storage']} isn't active on {self.node}: not looked at for "
                              f"volumes named for {self.word} {self.vmid}")
                continue
            left += [str(c["volid"]) for c in pve.pvesh_json(
                "get", f"/nodes/{self.node}/storage/{s['storage']}/content", "--content", content, "--vmid",
                str(self.vmid)) if str(c["volid"]) not in named]
        names = {v.split(":", 1)[1]: v.split(":", 1)[0] for v in named if ":" in v}
        if any(v.split(":", 1)[1] in names for v in left):   # the same name on another storage: the same volume?
            where = {s["storage"]: {k: s.get(k) for k in STORAGE_PLACE} for s in pve.pvesh_json("get", "/storage")}

            def same(v):
                sid, name = v.split(":", 1)
                return name in names and sid in where and where[sid] == where.get(names[name])
            left = [v for v in left if not same(v)]
        return sorted(left)

    def only_its_own(self):
        """Refuses (step `unreferenced volume`, never held: each refresh looks again) when a destroy would take a
        volume the guest's config doesn't name. Before a caller's first change, and by destroy() itself."""
        left = self.unreferenced()
        if left:
            # A copy, not a rescan and a move: a rescan puts it in this guest's config, where the next refresh's destroy
            # takes it, and Proxmox moves no disk of a template VM.
            keep = (f"`qm set <vmid> --scsiN <storage>:0,import-from={left[0]}` copies it to another VM"
                    if self.kind == "qemu" else "copy what's in it elsewhere")
            raise instance.BuildFailed(
                "refresh", "unreferenced volume", f"{self.word} {self.vmid} not destroyed: {', '.join(left)} on "
                f"{self.node} is named for it but isn't in its config, and Proxmox would delete it with the guest. To "
                f"keep it (root, on {self.node}): {keep}. Then, or if nothing needs it: "
                f"{', '.join(f'`pvesm free {v}`' for v in left)}. The next refresh then goes on")

    def destroy(self):
        if not self.ours():
            raise RuntimeError(f"{self.word} {self.vmid} isn't tagged {self.tags()}; not destroying it")
        self.only_its_own()
        self.ha(False)
        self.drop_replicas()   # before the destroy: Proxmox refuses one with jobs, and --purge skips their clean-up
        self.stop()
        pve.api_task(self.node, "delete", self.api(), "--purge", "1", "--destroy-unreferenced-disks", "1",
                 *(["--skiplock", "1"] if self.kind == "qemu" else []))   # pct destroy has no --skiplock
        self.log.line(f"{self.word} {self.vmid} destroyed")

    def discard(self):
        """The clean-up of a guest whose creation failed: destroy(), or, while a volume its config doesn't name stops
        that or its volumes can't be listed, retire(), so it never runs on beside the active one. Returns why it was
        kept, None once destroyed."""
        why = None
        if self.ours():   # else destroy() refuses it, untouched
            try:
                self.only_its_own()
            except instance.BuildFailed as e:
                if e.step != "unreferenced volume":
                    raise
                why = e.detail
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as e:
                why = (f"{self.word} {self.vmid} not destroyed: the volumes named for it couldn't be listed "
                       f"({type(e).__name__}). The next refresh tries again")
        if not why:
            self.destroy()
            return None
        self.log.line(f"{self.name}: stopped and kept: {why}")
        self.retire()
        return why

    def secret_values(self):
        """The template's secrets, {name in GUEST_SECRETS: value}: as launch.refresh read them up front, or read now
        (secretsrc.read_secrets) by a caller that didn't."""
        if self.values is None:
            self.values = secretsrc.read_secrets(self.lt, self.log)
        return self.values

    def push_secrets(self):
        """Each secret named in the template into GUEST_SECRETS (0600, root), under its `as` name if it has one: the
        values read before the guest was touched (secret_values)."""
        values = self.secret_values()
        for s in self.lt.get("secrets") or []:
            name = schema.secret_source(s)[-1]
            self.write_file(f"{GUEST_SECRETS}/{name}", values[name])
            self.log.line(f"{self.name}: secret {name} pushed")

    def file_content(self, f):
        """A template `files` entry's content: literal, or a known_hosts line for a host from its public key in
        SECRETS_DIR (kept there so it survives the other host's rebuilds)."""
        if "content" in f:
            return f["content"]
        with open(os.path.join(SECRETS_DIR, f["from"]), encoding="utf-8") as fh:
            return f"{f['knownHost']} {launch.public_key(fh.read(), f['from'], tuple(sshkeys.KEY_TYPES))}\n"

    def push_files(self):
        """The template's `files` (nothing secret, 0644), at launch."""
        for f in self.lt.get("files") or []:
            self.write_file(f["path"], self.file_content(f), public=True)
            self.log.line(f"{self.name}: {f['path']} written")

    def sync_files(self):
        """A running, up-to-date guest's `files` brought in line with the template: each one written only if it
        differs (a template change takes effect without a new slot, such as a mode switch written to a file
        under GUEST_CONFIG_DIR). Files the template no longer lists are left alone."""
        for f in self.lt.get("files") or []:
            want = self.file_content(f)
            code, out, _ = self.exec(f"cat '{f['path']}' 2>/dev/null", 60, "files")
            if code == 0 and out == want:
                continue
            self.write_file(f["path"], want, public=True)
            self.log.line(f"{self.name}: {f['path']} written (the template changed)")

    def launch_command(self):
        """The template's `launchCommand` (root, through the agent), after the secrets and files: e.g. start the
        services that need them. A failure fails the launch."""
        cmd = self.lt.get("launchCommand")
        if cmd:
            code, out, err = self.exec(cmd, 120, "launch command")
            if code != 0:
                raise instance.BuildFailed("refresh", "launch command", f"{self.name}: `{cmd}` exit {code}: {common.tail(err or out)}")
            self.log.line(f"{self.name}: launch command ran")

    def read_back(self):
        """Each `readBack` file (an SSH public key the guest made on its first start) from the guest into
        SECRETS_DIR, checked to be one key of the entry's type and written in a fixed shape, so a guest can't put
        anything else there (whatever consumes it may render it into an authorized_keys line). Returns the names whose
        key changed; what each held before is kept in self.replaced ({name: old text, "" for none}) for a handover that
        fails."""
        changed = []
        self.replaced = {}
        for r in self.lt.get("readBack") or []:
            code, out, err = self.exec(f"cat '{r['from']}'", 60, "read back")
            if code != 0:
                raise instance.BuildFailed("refresh", "read back", f"{self.name}: {r['from']}: exit {code}: {common.tail(err)}")
            if instance.stdout_cut(self):
                raise instance.BuildFailed("refresh", "read back", f"{self.name}: {r['from']}: cut by the guest agent")
            key = f"{launch.public_key(out, r['from'], (r.get('type', sshkeys.DEFAULT),))} {self.name}\n"
            dest = os.path.join(SECRETS_DIR, r["to"])
            try:
                with open(dest, encoding="utf-8") as f:
                    old = f.read()
            except FileNotFoundError:
                old = ""
            if old.split()[:2] != key.split()[:2]:
                with open(dest + ".new", "w", encoding="utf-8") as f:
                    f.write(key)
                os.replace(dest + ".new", dest)
                changed.append(r["to"])
                self.replaced[r["to"]] = old
                self.log.line(f"{self.name}: {r['from']} -> {dest}")
        return changed

    def mount_data(self):
        """The data volume (scsi1): formatted once (ext4, label DATA_LABEL) if it's blank, mounted at the
        template's mountPoint by its label (fstab), so a new root disk finds it again."""
        mp = self.lt["dataVolume"]["mountPoint"]
        label, marker = config.DATA_LABEL, f"{mp}/{config.CREATED_MARKER}"
        # The created marker is written once, so a refresh can show the volume (not a new one) came along.
        # Written and read by root in a directory a service may own, so a link it left isn't followed (noclobber for a
        # dangling one, too), nor a FIFO read, which would hang: anything but a plain file fails the launch. A service
        # already running could still swap it between the test and the read (BusyBox's dd has no nofollow).
        # Format only a blank volume: blkid -p exits 2 for "nothing found"; any other failure (an ambiguous probe, an
        # I/O error) stops here rather than risk wiping a volume that holds data.
        script = (f"set -eu\ndev={DATA_DEV}\nrc=0\nblkid -p \"$dev\" >/dev/null || rc=$?\n"
                  f"if [ $rc -eq 2 ]; then mkfs.ext4 -q -L {label} \"$dev\"; "
                  f"elif [ $rc -ne 0 ]; then echo \"blkid -p exit $rc on $dev: not formatting\" >&2; exit 1; fi\n"
                  f"mkdir -p '{mp}'\ngrep -q '^LABEL={label} ' /etc/fstab || "
                  f"echo 'LABEL={label} {mp} ext4 defaults,nofail 0 2' >> /etc/fstab\nmount -a\n"
                  # Not mounted: say so, and if the volume's label isn't naming.data_label (changed since it was
                  # made), what to do, rather than a bare exit 1.
                  f"if ! mountpoint -q '{mp}'; then have=$(blkid -o value -s LABEL \"$dev\" || true)\n"
                  f"if [ \"$have\" != '{label}' ]; then echo \"data volume $dev is labelled '$have', not "
                  f"naming.data_label '{label}': set naming.data_label back, or relabel it (e2label $dev {label}) "
                  f"and change LABEL=$have to LABEL={label} in the running guest's /etc/fstab at the same "
                  f"time\" >&2; else echo \"data volume LABEL={label} isn't mounted at {mp}\" >&2; fi\nexit 1\nfi\n"
                  f"[ -e '{marker}' ] || [ -L '{marker}' ] || "
                  f"(set -C; date -u +%Y-%m-%dT%H:%M:%SZ > '{marker}')\n"
                  f"if [ -L '{marker}' ] || [ ! -f '{marker}' ]; then "
                  f"echo \"{marker} isn't a plain file: look at the volume before using it\" >&2; exit 1; fi\n"
                  f"head -c 64 '{marker}'\n")
        code, out, err = self.exec(script, 120, "data volume")
        if code != 0:
            raise instance.BuildFailed("refresh", "data volume", common.tail(err or out))
        self.log.line(f"{self.name}: data volume mounted at {mp} {created_text(out)}")

    def healthy(self, command=None):
        """<command> (default: the template's whole health check) passes within HEALTH_TRIES tries. With the template's
        healthCheck.logPassing, a passing check's last line on stderr, if any, is logged: a check can pass and still
        say something an operator should read. Off by default, since a check may print a secret there."""
        log_passing = ((self.lt or {}).get("healthCheck") or {}).get("logPassing") is True
        for _ in range(HEALTH_TRIES):
            code, _, err = self.exec(command or pipeline.health_command(self.lt), 60, "health check")
            if code == 0:
                said = common.tail(err or "", 1).strip() if log_passing else ""
                if said:
                    self.log.line(f"{self.name}: health check passed, and said: {said[:200]}")
                return True
            time.sleep(HEALTH_WAIT)
        return False

    def handover(self):
        """The template's handoverCheck in this (new) slot, every HANDOVER_POLL s until it passes or HANDOVER_WAIT
        runs out: a check that uses the slot's own read-back key passes only once the service it talks to has taken
        that key. Returns True if it passed."""
        end = time.monotonic() + HANDOVER_WAIT
        while True:
            code, _, _ = self.exec(self.lt["handoverCheck"]["command"], HANDOVER_EXEC, "handover")
            if code == 0:
                return True
            if time.monotonic() + HANDOVER_POLL > end:
                return False
            time.sleep(HANDOVER_POLL)

    def put_keys_back(self):
        """A handover that failed: each key read_back() replaced goes back to what it was (a file it made is
        removed), so the service that uses it keeps, or gets again when hooks.after_readback runs, the old slot's
        key. Returns the names put back."""
        back = []
        for to, old in (getattr(self, "replaced", None) or {}).items():
            dest = os.path.join(SECRETS_DIR, to)
            if old:
                with open(dest + ".new", "w", encoding="utf-8") as f:
                    f.write(old)
                os.replace(dest + ".new", dest)
            else:
                try:
                    os.remove(dest)
                except FileNotFoundError:
                    pass
            back.append(to)
            self.log.line(f"{self.name}: {dest} put back to the old slot's key")
        return back

    def prepare(self, data=True):
        """After a start from a new image: secrets and files in, data volume mounted, the launch command, the GitHub
        runner registered, health check, and GitHub seeing the runner online. <data> False: a two-slots slot that is
        to take over a data volume it doesn't have yet: secrets and files only, then healthCheck.baked alone (what
        the image makes true without the volume); twoslots.handover_data does the rest once it has it."""
        self.push_secrets()
        self.push_files()
        if not data:
            if not self.healthy(self.lt["healthCheck"]["baked"]):
                raise instance.BuildFailed("refresh", "health check", f"{self.name}: `{self.lt['healthCheck']['baked']}` "
                                           f"didn't pass in {HEALTH_TRIES} tries (before its data volume)")
            return
        if self.lt.get("dataVolume"):
            self.mount_data()
        self.launch_command()
        if self.lt.get("githubRunner"):
            self.register_runner()
        if not self.healthy():
            raise instance.BuildFailed("refresh", "health check", f"{self.name}: `{pipeline.health_command(self.lt)}` "
                              f"didn't pass in {HEALTH_TRIES} tries")
        if self.lt.get("githubRunner"):
            status = self.wait_online()
            if not status.startswith("online"):
                raise instance.BuildFailed("refresh", "runner online", f"{self.name}: GitHub sees the runner as '{status}' "
                                  f"after {ONLINE_TRIES * ONLINE_WAIT} s")

    def runner_app(self, *args):
        """The template's GitHub App helper on this node (githubRunner.app), as root; its stdout. Only `status` is
        ever shown: a token is passed on, never printed or put in an error."""
        return pve.run(["bash", os.path.join(RUNNER_LIB, self.lt["githubRunner"]["app"], "github-app.sh"), *args],
                   timeout=120)

    def runner_status(self):
        """'online busy=false', 'offline busy=false', 'absent' (GitHub's view of the runner), or raises. Asked through
        the GitHub App helper on the node running the refresh, whichever node the guest is on."""
        lines = self.runner_app("status").strip().splitlines()
        return lines[-1] if lines else ""

    def wait_online(self):
        status = ""
        for _ in range(ONLINE_TRIES):
            try:
                status = self.runner_status()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                status = f"unknown ({type(e).__name__})"
            if status.startswith("online"):
                break
            time.sleep(ONLINE_WAIT)
        self.log.line(f"{self.name}: GitHub sees the runner {status}")
        return status

    def register_runner(self):
        """A one-hour registration token from the App helper on this node, straight into githubRunner.register (root
        in the guest) on `qm guest exec --pass-stdin` on the guest's node, as secrets go: never an argument, a log line
        or an error message. register.sh refuses while a job runs; it registers with --replace."""
        try:
            token = self.runner_app("registration-token").strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            raise instance.BuildFailed("refresh", "register", f"{self.name}: no registration token from the GitHub App "
                              f"({type(e).__name__})") from None
        if not token or "\n" in token:
            raise instance.BuildFailed("refresh", "register", f"{self.name}: the GitHub App gave no registration token")
        local = pve.here()
        qm = [pve.QM if self.node == local else "qm", "guest", "exec", str(self.vmid), "--pass-stdin", "1", "--timeout",
              "180", "--", *self.lt["githubRunner"]["register"]]
        argv = qm if self.node == local else pve.node_ssh(self.node, f"root@{self.node}", shlex.join(qm))
        try:
            res = json.loads(self.agent_stdin(argv, token + "\n", 300))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
            raise instance.BuildFailed("refresh", "register", f"{self.name} on {self.node}: registration failed "
                              f"({type(e).__name__}{instance.refused_why(e)})") from None
        finally:
            token = None
        code = res.get("exitcode") if isinstance(res, dict) else None
        if code != 0:
            err = (res.get("err-data") or res.get("out-data") or "") if isinstance(res, dict) else ""
            raise instance.BuildFailed("refresh", "register", f"{self.name}: registration exit {code}: {common.tail(err, 3)}")
        self.registered = True
        self.log.line(f"{self.name}: runner registered with GitHub")


# An LXC launch template's guest: made through the cluster API from its image in <STORAGE>:vztmpl, its host keys,
# secrets and files written into the stopped root filesystem before its first start (`pct push` needs a running
# container), then driven by `pct exec` on its node like the build's containers.
SSH_KEYGEN = config.env("SSH_KEYGEN", "ssh-keygen")
# Our host keys the only ones sshd offers: a new root filesystem's first start is a first boot (pct create deletes
# /etc/machine-id, and so does a refresh: first_boot()), so Debian trixie's sshd-keygen.service (ConditionFirstBoot=yes,
# ssh-keygen -A) makes the types that are missing then; with a HostKey line sshd loads only the keys named. In
# BASELINE_SKIP_LXC.
# A same-identity container's `launchHook`: launch-hooks/<name>.sh in the tree (config.TREE: --root, else the site
# config's tree), run as root on the container's node.


def hooks_dir():
    return os.path.join(config.TREE, "launch-hooks")



HOOK_WAIT = 300   # seconds


def host_key_conf(types):
    """The sshd drop-in naming a container's host keys, as (directory, file, text)."""
    return (f"{sshkeys.SSH_DIR}/sshd_config.d", config.HOST_KEY_DROPIN, sshkeys.sshd_conf(types))


HOST_KEY_CONF = host_key_conf((sshkeys.DEFAULT,))   # a template's that names no type
# What `pct create` does to a new container's root filesystem (pve-container's Setup/Base.pm post_create_hook) that a
# same-identity refresh's extract (EXTRACT) doesn't, done by first_boot() before the new root filesystem's first start:
# - its /etc/machine-id deleted (clear_machine_id), so that start is a first boot, as a created container's is. The
#   image's is empty (the seal's), and systemd counts an empty one as no first boot (machine-id(5)), so without this a
#   refreshed container's first start ran no ConditionFirstBoot=yes unit and applied no presets, unlike a created one.
# - the image's snakeoil key deleted and a first-boot unit installed that makes the guest's own pair (Debian.pm,
#   snakeoil_fixup; Ubuntu's setup is Debian's), when the image has the key: one that keeps ssl-cert without an
#   enabled ssl-cert.service (integrity.STRIP_SNAKEOIL leaves the pair then), where Proxmox's unit is the only thing
#   that makes a guest's pair. Without this, every container refreshed from that image kept the image's private key.
#   The image normally holds Proxmox's unit and its link already (the build container's create made them): they're kept
#   as they are, so a refreshed container's match a created one's; a missing one is written (SNAKEOIL_UNIT_TEXT,
#   Proxmox's unit as Debian.pm writes it). Every parent pvebakery builds from boots systemd, so Proxmox's check for it
#   isn't repeated. The key, the pair the unit makes and its hash link are in the baseline's skips
#   (integrity.keeps_ssl_cert).
SNAKEOIL_KEY = ("/etc/ssl/private", "ssl-cert-snakeoil.key")
SNAKEOIL_UNIT_DIR, SNAKEOIL_UNIT = "/etc/systemd/system", "proxmox-regenerate-snakeoil.service"
SNAKEOIL_WANTS = "/etc/systemd/system/first-boot-complete.target.wants"
SNAKEOIL_UNIT_TEXT = """[Unit]
Description="Regenerate pre-generated snakeoil certificate and key-pair once"
ConditionPathExists=/etc/ssl/certs/ssl-cert-snakeoil.pem
ConditionFirstBoot=yes
Wants=first-boot-complete.target
Before=first-boot-complete.target

[Service]
Type=oneshot
ExecStart=make-ssl-cert -f generate-default-snakeoil
"""
# A same-identity container's rollback: the old root filesystem a refresh parked as unused0, and its node, on a
# line of its own under the <NOTE_PREFIX>-image one. Host side like the image line; a refresh frees only this volume.
NOTE_ROLLBACK = re.compile(r"^" + re.escape(NOTE_PREFIX) + r"-rollback: (\S+) on (\S+)$", re.M)
# Run as root on the guest's node: a refresh's new root filesystem, from the image as `pct create` extracts one
# (PVE/LXC/Create.pm restore_archive): the empty dataset given to the container's mapped root, then tar run as that
# root, so owners come out as they do for a created container. Only into a new, empty directory. Exit 3: refused.
EXTRACT = r"""set -euo pipefail
archive=$1 dest=$2
if [ -L "$dest" ] || [ ! -d "$dest" ] || [ -n "$(ls -A "$dest")" ]; then
  echo "$dest isn't a new, empty dataset; nothing extracted" >&2; exit 3
fi
chown 100000:100000 "$dest"
chmod 755 "$dest"
cd "$dest"
zstd -q -dc -- "$archive" | lxc-usernsexec -m u:0:100000:65536 -m g:0:100000:65536 -- tar -xpf - -C "$dest" \
  --numeric-owner --xattrs --xattrs-include='user.*' --xattrs-include='security.capability' --acls --sparse \
  --anchored --exclude='./dev/*' --warning=no-file-ignored --warning=no-xattr-write
"""
EXTRACT_WAIT = 900
# Run on the guest's node as the container's mapped root (lxc-usernsexec), so whatever it makes is the container's
# root's and nothing outside the tree that host root could reach is writable. <dir> is absolute in the container; each
# of its components must be a real directory (made 0755 if missing), never a symlink, and the result must resolve
# inside the tree (as the build's export refuses a /var/log out of it). The content comes on
# stdin, into a new file (noclobber: never through a planted link) renamed over the old one. `link <name> <target>`
# makes a symlink the same way (renamed over <name>, never into a directory it names). `exists <name>`: exit 0 if
# <name> is there (a file, or a link, not followed), 4 if it or a directory on the way isn't (its own code: under
# set -e any failed command exits 1, which must never read as "not there"), and makes nothing.
# Exit 3: refused.
ROOTFS = r"""set -eu
root=$1 dir=$2 op=$3
shift 3
[ "$dir" != / ] || dir=   # a file directly under /: "$real$dir" is then the tree itself
real=$(cd "$root" && pwd -P)
p=$real
for c in $(printf '%s' "$dir" | tr / ' '); do
  if [ -L "$p/$c" ]; then echo "$dir: a symlink in the container's tree; nothing written" >&2; exit 3; fi
  if [ ! -d "$p/$c" ]; then
    if [ "$op" = exists ]; then exit 4; fi
    mkdir -m 755 "$p/$c"
  fi
  p=$p/$c
done
cd "$p"
if [ "$(pwd -P)" != "$real$dir" ]; then echo "$dir resolves outside the container's tree; nothing written" >&2; exit 3; fi
case $op in
  chmod) chmod "$1" . ;;
  rm) rm -f -- "$@" ;;
  exists) if [ -e "$1" ] || [ -L "$1" ]; then exit 0; else exit 4; fi ;;
  link)
    if [ -d "$1" ] && [ ! -L "$1" ]; then echo "$dir/$1 is a directory; no link made" >&2; exit 3; fi
    rm -f -- "$1@TEMP_SUFFIX@"
    ln -s -- "$2" "$1@TEMP_SUFFIX@"
    mv -fT -- "$1@TEMP_SUFFIX@" "$1" ;;
  write)
    if [ -L "$1" ] || [ -d "$1" ]; then echo "$dir/$1 is a symlink or a directory; not written" >&2; exit 3; fi
    rm -f -- "$1@TEMP_SUFFIX@"
    umask 077
    set -C
    cat > "$1@TEMP_SUFFIX@"
    chmod "$2" "$1@TEMP_SUFFIX@"
    mv -f -- "$1@TEMP_SUFFIX@" "$1" ;;
esac
"""


class CtGuest(Guest):
    """A container made from an LXC launch template, on its own node, through the cluster API and `pct exec` there.
    Unprivileged with nesting, as the build's containers."""
    kind, word, sid_prefix = "lxc", "CT", "ct"
    hooked = False   # launch_hook() ran: a refresh put back must run it again for the old root filesystem
    host_keys = None   # read_host_keys()

    def on_node(self, argv, input="", timeout=120, capped=False):
        """<argv> (pct, pvesm or lxc-usernsexec) on this guest's node: here, or over the nodes' pinned root SSH as
        Guest.write_file does. Returns the CompletedProcess; raises TimeoutExpired. capped: the output is the guest's
        (pct exec), so at most common.OUTPUT_MAX of it is kept."""
        local = pve.here()
        if self.node == local:
            argv = [{"pct": pve.PCT, "pvesm": pve.PVESM, "lxc-usernsexec": pve.LXC_USERNSEXEC}[argv[0]], *argv[1:]]
        else:
            argv = pve.node_ssh(self.node, f"root@{self.node}", shlex.join(argv))
        if capped:
            return common.run_capped(argv, input, timeout)
        return subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)

    def net(self):
        n = self.lt["network"]
        mac = n["macs"][self.lt["vmids"].index(self.vmid)] if n.get("macs") else n.get("mac")
        ip = "dhcp" if n["address"] == "dhcp" else n["address"] + (f",gw={n['gateway']}" if n.get("gateway") else "")
        return (f"name=eth0,bridge={n['bridge']}" + (f",hwaddr={mac}" if mac else "")
                + (f",tag={n['vlan']}" if n["vlan"] else "") + f",ip={ip}")

    def create_from(self, image_file, want_gib, onboot=False):
        """Made stopped and not started at boot; activate() turns that on once it has passed its health check. The
        data volume (mp1) is a ZFS dataset Proxmox makes with it, owned by the container's root, mounted at its path
        and left out of vzdump (backup=0) unless the template's dataVolume.backup is true: made here once. A swap can
        change those two settings on its line (configdrift.drift_config); nothing in the pipeline touches the volume
        itself again."""
        dv = self.lt.get("dataVolume")
        launch.check_image(self.node, image_file)
        pve.run_task(self.node, ("create", f"/nodes/{self.node}/lxc", "--vmid", str(self.vmid),
                 "--ostemplate", f"{config.STORAGE}:vztmpl/{image_file}", "--hostname", self.lt.get("hostname") or self.name,
                 "--tags", self.tags(),
                 "--unprivileged", "1", "--features", "nesting=1", "--memory", str(self.lt["memoryMiB"]),
                 *(["--swap", str(self.lt["swapMiB"])] if "swapMiB" in self.lt else []),
                 "--cores", str(self.lt["cores"]), *self.cpu_units(),
                 "--rootfs", f"{instance.DISK_STORAGE}:{want_gib}", "--net0", self.net(),
                 *(["--mp1", f"{instance.DISK_STORAGE}:{dv['sizeGiB']},mp={dv['mountPoint']},"
                             f"backup={int(dv.get('backup', False))}"] if dv else []),
                 "--onboot", "1" if onboot else "0", "--start", "0", "--description", launch.image_note(image_file)),
                 instance.CREATE_LIMIT,
                 call=lambda *a, timeout: instance.create_guest(f"CT {self.vmid}", self.node, [config.PVESH, *a],
                                                                timeout))
        self.log.line(f"{self.name}: CT {self.vmid} created from {image_file}")

    def restore_etc(self, image_file):
        """Before the first start of a container create_from made: the image's cron and shadow files back over the
        create's, so it matches its baseline (instance.restore_etc). A same-identity refresh extracts the image itself,
        with no create, so its files are the image's already."""
        instance.restore_etc(self.node, self.path_of(f"{config.STORAGE}:vztmpl/{image_file}"),
                             self.path_of(self.disk()), self.name, "refresh", self.log)

    def disk(self):
        return self.config()["rootfs"].split(",", 1)[0]

    def start(self):
        pve.api_task(self.node, "create", self.api("/status/start"))
        # Under HA the call only asks HA to start it and returns: wait until it runs, so pct exec finds it.
        end = time.monotonic() + instance.SHUTDOWN_TIMEOUT
        while self.status() != "running":
            if time.monotonic() > end:
                raise instance.BuildFailed("refresh", "boot", f"{self.name} still {self.status()} after its start")
            time.sleep(2)
        self.wait_agent()

    def wait_agent(self):
        """Up: booted, with a default route (the build's CT_READY)."""
        code, out, err = self.exec(instance.CT_READY, instance.READY_WAIT + 120)
        if code != 0:
            raise instance.BuildFailed("refresh", "boot", f"{self.name}: not up with a default route: "
                              + ("timed out" if code is None else common.tail(err or out, 3)))

    def exec(self, script, timeout, step="exec"):
        try:
            p = self.on_node(["pct", *instance.ct_exec_args(self.vmid)], input=script, timeout=timeout, capped=True)
        except subprocess.TimeoutExpired as e:
            dec = lambda x: x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "")
            return None, dec(e.stdout), dec(e.stderr)
        return p.returncode, p.stdout, p.stderr

    def write_file(self, path, content, stage="refresh", public=False):
        """Into the running container (sync_files), on stdin through pct exec on its node, never an argument. A new
        container's go into its root filesystem before it starts (push_identity)."""
        d = os.path.dirname(path)
        tmp = path + config.TEMP_SUFFIX
        write = (f"umask 022 && mkdir -p '{d}' && cat > '{tmp}' && chmod 644 '{tmp}' && "
                 f"mv -f '{tmp}' '{path}'" if public else instance.secret_write(path, "'"))
        try:
            p = self.on_node(["pct", "exec", str(self.vmid), "--", "/bin/sh", "-c", write], input=content)
        except subprocess.TimeoutExpired:
            p = None
        if p is None or p.returncode != 0:
            raise instance.BuildFailed(stage, "secrets", f"{os.path.basename(path)} not written "
                              f"({'timed out' if p is None else f'exit {p.returncode}'})")

    def write_rootfs(self, root, op, d, *args, content="", what, ok=(0,)):
        """ROOTFS on the stopped container's root filesystem <root> (its dataset on the node), as its mapped root.
        Never the content in an argument or a message: only the script's own refusal (exit 3) is passed on. Any exit
        not in <ok> fails the refresh; returns the exit."""
        try:
            script = ROOTFS.replace("@TEMP_SUFFIX@", config.TEMP_SUFFIX)
            p = self.on_node(["lxc-usernsexec", *instance.ID_MAP, "--", "/bin/sh", "-c", script, "sh", root, d, op, *args],
                             input=content)
        except subprocess.TimeoutExpired:
            raise instance.BuildFailed("refresh", "root filesystem", f"{self.name}: {what}: timed out") from None
        if p.returncode not in ok:
            why = (p.stderr.strip().splitlines() or ["refused"])[-1] if p.returncode == 3 else f"exit {p.returncode}"
            raise instance.BuildFailed("refresh", "root filesystem", f"{self.name}: {what} not "
                                       f"{'checked' if op == 'exists' else 'written'}: {why}")
        return p.returncode

    def rootfs_has(self, root, d, name):
        """Whether <d>/<name> is in the stopped root filesystem <root> (ROOTFS's exists: a link counts, unfollowed).
        Fails the refresh, as write_rootfs, if the check itself can't run or is refused (a link on the way)."""
        return self.write_rootfs(root, "exists", d, name, what=f"{d}/{name}", ok=(0, 4)) == 0

    def first_boot(self, root):
        """What `pct create` does to a new root filesystem and a refresh's extract doesn't (see SNAKEOIL_KEY): the
        machine-id deleted, so its first start is a first boot, and the image's snakeoil key, if it has one, deleted,
        with the first-boot unit that makes the guest's own pair written and enabled where the image lacks them."""
        self.write_rootfs(root, "rm", "/etc", "machine-id", what="/etc/machine-id")
        if not self.rootfs_has(root, *SNAKEOIL_KEY):
            return
        if not self.rootfs_has(root, SNAKEOIL_UNIT_DIR, SNAKEOIL_UNIT):
            self.write_rootfs(root, "write", SNAKEOIL_UNIT_DIR, SNAKEOIL_UNIT, "644", content=SNAKEOIL_UNIT_TEXT,
                              what=f"{SNAKEOIL_UNIT_DIR}/{SNAKEOIL_UNIT}")
        if not self.rootfs_has(root, SNAKEOIL_WANTS, SNAKEOIL_UNIT):
            self.write_rootfs(root, "link", SNAKEOIL_WANTS, SNAKEOIL_UNIT, f"{SNAKEOIL_UNIT_DIR}/{SNAKEOIL_UNIT}",
                              what=f"{SNAKEOIL_WANTS}/{SNAKEOIL_UNIT}")
        self.write_rootfs(root, "rm", *SNAKEOIL_KEY, what="the image's snakeoil key")
        self.log.line(f"{self.name}: the image's snakeoil key deleted; {SNAKEOIL_UNIT} makes its own at its first boot")

    def host_key(self, name, t):
        """The host key <name> of type <t> (the template's hostKey) in SECRETS_DIR, private key and .pub, made there on
        the first launch or swap that names it, so it outlives every container made from the template. Checked: the
        .pub is one key of that type, the private key's. Returns (private key text, .pub line)."""
        path = os.path.join(SECRETS_DIR, name)

        def keygen(cant, *args):
            try:
                return pve.run([SSH_KEYGEN, *args, "-f", path], input="")
            except subprocess.CalledProcessError as e:
                raise instance.BuildFailed("refresh", "host key", f"{name}: this node's ssh-keygen {cant}: "
                                           + common.tail(e.stderr or "", 1)) from None
        if not (os.path.isfile(path) and os.path.getsize(path)):
            for x in (path, path + ".pub"):
                if os.path.lexists(x):
                    os.remove(x)
            os.makedirs(SECRETS_DIR, exist_ok=True)
            keygen(f"can't make a {t} key{sshkeys.needs(t)}", "-q", *sshkeys.KEY_TYPES[t].keygen, "-N", "",
                   "-C", f"root@{self.name}")
            self.log.line(f"{self.name}: new SSH host key {name} ({t}) in {SECRETS_DIR}")
        with open(path + ".pub", encoding="utf-8") as f:
            pub = sshkeys.parse(f.read(), (t,))
        if not pub:   # most likely the template gave the name of a key it had another type
            raise instance.BuildFailed("refresh", "host key", f"{name}.pub isn't one {t} public key, and a key that's "
                                       "there is never made again: a key of another type needs a name of its own")
        cant = "can't read it (damaged, or it has a passphrase"
        if sshkeys.KEY_TYPES[t].since:   # made on another node, say
            cant += f", or this node's OpenSSH is older than {sshkeys.KEY_TYPES[t].since}, which {t} needs"
        if launch.public_key(keygen(cant + ")", "-y"), name, (t,)) != pub:
            raise instance.BuildFailed("refresh", "host key", f"{name}.pub isn't {name}'s public key")
        with open(path, encoding="utf-8") as f:
            return f.read(), f"{pub} root@{self.name}\n"

    def read_host_keys(self):
        """The template's host keys, made if they aren't there yet (host_key), for push_identity: before anything of
        the container is made or changed, so one this node can't make or read fails with nothing to undo."""
        self.host_keys = [(sshkeys.KEY_TYPES[t].file, *self.host_key(name, t))
                          for name, t in sshkeys.host_keys(self.lt)]

    def check_host_keys(self):
        """In the running container: its OpenSSH reads each host key of the template and its sshd offers those alone. A
        type newer than the image's OpenSSH fails here, with the old root filesystem put back, and not silently (sshd
        starts with the keys it can load). A template with the one default key isn't asked: its health check is."""
        types = [t for _, t in sshkeys.host_keys(self.lt)]
        if not types or types == [sshkeys.DEFAULT]:
            return
        code, out, err = self.exec("set -eu\n" + sshkeys.offered_script(types, only=True), 60, "host keys")
        if code != 0:
            raise instance.BuildFailed("refresh", "host keys", f"{self.name}: sshd wouldn't offer {' and '.join(types)}"
                                       f"{''.join(map(sshkeys.needs, types))}: "
                                       + ("timed out" if code is None else common.tail(err or out)))
        self.log.line(f"{self.name}: sshd offers {' and '.join(types)}")

    def path_of(self, vol):
        """The node's path of volume <vol> (a container's dataset), or BuildFailed."""
        try:
            r = self.on_node(["pvesm", "path", vol])
        except subprocess.TimeoutExpired:
            r = None
        root = r.stdout.strip() if r is not None and r.returncode == 0 else ""
        if not root.startswith("/"):
            raise instance.BuildFailed("refresh", "root filesystem", f"{self.name}: no path for {vol}")
        return root

    def push_identity(self, vol=None):
        """Before the first start of a root filesystem (the container's, or <vol>, a refresh's new one, which first gets
        what `pct create` would have done: first_boot()): the host keys (and no other: Proxmox's create made its
        own) with the sshd drop-in that makes them the only ones offered, the secrets (GUEST_SECRETS 0700, each
        0600) and the files (0644), as the container's mapped root."""
        root = self.path_of(vol or self.disk())
        if vol:   # a refresh's: what the extract left out of `pct create` (a launch's create did it already)
            self.first_boot(root)
        named = sshkeys.host_keys(self.lt)
        if named:
            if self.host_keys is None:
                self.read_host_keys()
            types = [t for _, t in named]
            self.write_rootfs(root, "rm", sshkeys.SSH_DIR, *sshkeys.other_files(types),
                              what="Proxmox's other host keys")
            for file, key, pub in self.host_keys:
                self.write_rootfs(root, "write", sshkeys.SSH_DIR, file, "600", content=key, what="host key")
                self.write_rootfs(root, "write", sshkeys.SSH_DIR, file + ".pub", "644", content=pub, what="host key")
            d, f, conf = host_key_conf(types)
            self.write_rootfs(root, "write", d, f, "644", content=conf, what=f"{d}/{f}")
            self.log.line(f"{self.name}: host key {' and '.join(n for n, _ in named)} written, the only "
                          f"{'one' if len(named) == 1 else 'ones'} sshd offers")
        sec = self.lt.get("secrets") or []
        if sec:
            values = self.secret_values()
            self.write_rootfs(root, "chmod", GUEST_SECRETS, "700", what=GUEST_SECRETS)
        for s in sec:
            name = schema.secret_source(s)[-1]
            self.write_rootfs(root, "write", GUEST_SECRETS, name, "600", content=values[name], what=f"secret {name}")
            self.log.line(f"{self.name}: secret {name} written")
        for f in self.lt.get("files") or []:
            self.write_rootfs(root, "write", os.path.dirname(f["path"]), os.path.basename(f["path"]), "644",
                              content=self.file_content(f), what=f["path"])
            self.log.line(f"{self.name}: {f['path']} written")

    def mount_data(self):
        """mp1 mounted at its path (Proxmox mounts it), and the created marker written once, so a refresh can
        show the same volume came along. As the container's root, in a directory its service may own: never through
        a link that service planted. The write is
        noclobber (O_EXCL: a dangling link isn't followed) and the read dd's nofollow (a link fails it) and nonblock (a
        FIFO reads as empty at once), so the worst a planted name does is fail the launch or refresh (put back), never
        a root write or read elsewhere, nor a hang."""
        mp = self.lt["dataVolume"]["mountPoint"]
        f = f"{mp}/{config.CREATED_MARKER}"
        code, out, err = self.exec(f"set -eu\nmountpoint -q '{mp}'\n[ -e '{f}' ] || [ -L '{f}' ] || "
                                   f"(set -C; date -u +%Y-%m-%dT%H:%M:%SZ > '{f}')\n"
                                   f"dd if='{f}' iflag=nofollow,nonblock bs=64 count=1 status=none\n", 120)
        if code != 0:
            raise instance.BuildFailed("refresh", "data volume", f"{self.name}: {mp}: "
                              + ("timed out" if code is None else common.tail(err or out)))
        self.log.line(f"{self.name}: data volume at {mp} {created_text(out)}")

    def launch_hook(self):
        """The template's `launchHook` (launch-hooks/<name>.sh): run as root on the container's node with its VMID,
        after the start and before the health check, for what only the cluster can give a running container and no
        image may hold (API tokens or a node key, say, recreated each time). Its output is logged
        (it prints no secret); a failure fails the launch or refresh."""
        name = self.lt["launchHook"]
        with open(os.path.join(hooks_dir(), f"{name}.sh"), encoding="utf-8") as f:
            script = f.read()
        self.hooked = True   # from here the old root filesystem's credentials may be gone: a put-back runs it again
        try:
            r = launch.node_run(self.node, ["/bin/bash", "-c", script, f"{name}.sh", str(self.vmid)], HOOK_WAIT)
        except subprocess.TimeoutExpired:
            raise instance.BuildFailed("refresh", "launch hook", f"{self.name}: {name}: timed out after {HOOK_WAIT} s") from None
        for line in r.stdout.strip().splitlines():
            self.log.line(f"{self.name}: {line}")
        if r.returncode != 0:
            raise instance.BuildFailed("refresh", "launch hook", f"{self.name}: {name}: exit {r.returncode}: "
                              + common.tail(r.stderr or r.stdout, 3))

    def prepare(self):
        """After the first start (its secrets and files went in before it): its host keys, data volume, launch hook,
        launch command, health check."""
        self.check_host_keys()
        if self.lt.get("dataVolume"):
            self.mount_data()
        if self.lt.get("launchHook"):
            self.launch_hook()
        self.launch_command()
        if not self.healthy():
            raise instance.BuildFailed("refresh", "health check", f"{self.name}: `{pipeline.health_command(self.lt)}` "
                              f"didn't pass in {HEALTH_TRIES} tries")

    def park(self):
        """A launch that didn't finish: out of HA, not started at boot, stopped; kept with its data volume for a
        look. Errors are logged, not raised over the launch's own. Its caller keeps a stop waiting meanwhile
        (recovery.stop_deferred)."""
        for step in (lambda: self.ha(False), lambda: self.onboot(False), self.stop):
            try:
                step()
            except Exception as e:
                self.log.line(f"{self.name}: parking it: {type(e).__name__}: {e}")

    # ---- the same-identity refresh: a root filesystem swap ------------------------------------------------------
    def volumes(self, node=None):
        """This container's volumes on DISK_STORAGE on <node> (default its own), as volids."""
        return {str(c.get("volid")) for c in pve.pvesh_json("get", f"/nodes/{node or self.node}/storage/{instance.DISK_STORAGE}"
                                                         "/content", "--vmid", str(self.vmid))}

    def next_rootfs(self):
        """The volid a new root filesystem dataset gets: subvol-<vmid>-disk-<N>, N past every such volume on any online
        node and in the config, so its replicas never meet a stale one of the same name. Named before it's made, so
        the swap's marker can record it first."""
        names = set(self.volumes())
        for n in pve.online_nodes()[0]:
            if n != self.node:
                names |= self.volumes(n)
        names |= {str(v).split(",", 1)[0] for v in self.config().values()}
        pat = re.compile(rf"{instance.DISK_STORAGE}:subvol-{self.vmid}-disk-(\d+)")
        k = 1 + max([int(m.group(1)) for m in map(pat.fullmatch, names) if m] or [-1])
        return f"{instance.DISK_STORAGE}:subvol-{self.vmid}-disk-{k}"

    def new_rootfs(self, vol, gib):
        """<vol> (next_rootfs()) made: a new, empty root filesystem dataset beside the running container's."""
        pve.pvesh("create", f"/nodes/{self.node}/storage/{instance.DISK_STORAGE}/content", "--vmid", str(self.vmid),
              "--filename", vol.split(":", 1)[1], "--size", f"{gib}G", "--format", "subvol")
        self.log.line(f"{self.name}: new root filesystem {vol} ({gib} GiB)")

    def extract(self, image_file, vol):
        """The image into new root filesystem <vol>, on the node, as pct create does (EXTRACT)."""
        launch.check_image(self.node, image_file)
        archive = self.path_of(f"{config.STORAGE}:vztmpl/{image_file}")
        try:
            r = launch.node_run(self.node, ["/bin/bash", "-c", EXTRACT, "bash", archive, self.path_of(vol)], EXTRACT_WAIT)
        except subprocess.TimeoutExpired:
            raise instance.BuildFailed("refresh", "extract", f"{self.name}: {image_file} into {vol}: timed out") from None
        if r.returncode != 0:
            raise instance.BuildFailed("refresh", "extract", f"{self.name}: {image_file} into {vol}: exit {r.returncode}: "
                              + common.tail(r.stderr or r.stdout, 3))
        self.log.line(f"{self.name}: {image_file} extracted into {vol}")

    def free(self, vol):
        """Volume <vol> deleted on the node, if it's there."""
        if vol not in self.volumes():
            return
        r = self.on_node(["pvesm", "free", vol], timeout=300)
        if r.returncode != 0 or vol in self.volumes():
            raise instance.BuildFailed("refresh", "free", f"{self.name}: {vol} not deleted: "
                              + common.tail(r.stderr or r.stdout or f"exit {r.returncode}", 2))
        self.log.line(f"{self.name}: {vol} deleted")

    def swap(self, rootfs, size, unused, note, config=None):
        """Stopped: <rootfs> the root filesystem, of <size> ("8G"; "": not known, so none is written), the one it
        replaces as unused0 (setting unused0 replaces whatever that line named), with the rootfs line's own
        options as they are (mountoptions, acl, quota: set by hand, the template has none), the description
        <note> (a refresh's carries no rollback line until the check passed), and <config>, the template drift's lines
        (drift_config; mp1's mount path and backup= among them), in the same call. Everything else in the config stays.
        Unlike qm for a VM's scsi0, pct doesn't add the replaced rootfs as an unusedN by itself (seen on test and live
        refreshes), so unused0 is the only line naming it; a duplicate would show as an unrecorded unusedN, which
        stops the next refresh before it changes anything."""
        own = [x for x in str(self.config()["rootfs"]).split(",")[1:] if x.partition("=")[0] != "size"]
        line = ",".join([rootfs, *([f"size={size}"] if size else []), *own])
        pve.api_task(self.node, "set", self.api("/config"), "--rootfs", line, "--unused0", unused,
                 "--description", note, *configdrift.config_args(config or {}))

    def swap_back(self, old, new, size, image, log, config=None):
        """A refresh that failed after the stop: the old root filesystem back with its own <size>, the new one
        kept as unused0 (recorded, so the next refresh frees it before its own swap), running again. Errors are
        logged, not raised over the original failure; the ❌ says what state it's in."""
        try:
            self.stop()
            if self.disk() == new:   # its config (drift_config) went in with it: back as it was
                self.swap(old, size, new, launch.image_note(image, (new, self.node)), config)
            else:   # the swap never happened: the new one is still only a volume
                self.free(new)
                # Its config lines put back anyway (they're the values it had, so it's idempotent): a Proxmox that
                # applied some of the call's lines and not the root filesystem would otherwise start the old root
                # filesystem with, say, the new mount path. Stopped, so applied at once.
                # A failed set is logged and the start goes on: the old root filesystem starting matters more, and
                # a mount path left wrong should fail closed (the guest's own check of its mount path).
                if config:
                    try:
                        pve.api_task(self.node, "set", self.api("/config"), *configdrift.config_args(config))
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                        log.line(f"{self.name}: its config lines not set again ({type(e).__name__}): starting {old} "
                                 "anyway")
            self.start()
        except Exception as e:
            log.line(f"{self.name}: putting {old} back failed too: {type(e).__name__}: {e}")
            raise instance.BuildFailed("refresh", "restore", f"{self.name} may be down: the new root filesystem failed and "
                              f"putting {old} back failed too ({type(e).__name__}); see the journal") from None
        if self.hooked:   # the new root filesystem's hook replaced the credentials the old one had: new ones for it
            try:
                self.launch_hook()
            except Exception as e:   # logged; the refresh's own failure is what's raised
                log.line(f"{self.name}: {old} runs again, but its launch hook failed ({type(e).__name__}: "
                         f"{common.tail(str(getattr(e, 'detail', e)), 1)}); the next refresh runs it again")
