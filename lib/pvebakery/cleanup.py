"""pvebakery.cleanup: what a build that was cut off (killed, its node gone down) left behind: its instances and its
staging directory, removed by the next build that comes by. Other builds may be running, so each thing's owner
(owner.py) is asked about first, and only what's surely left over goes.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import os
import shlex
import shutil
import subprocess

from pvebakery import cluster, config, instance, jobs, owner, pve, room, schedule


class Leftovers:
    """Tells what a cut-off build left from what a running one uses, for the build with owner token <mine>. What it
    asks the cluster is asked once: a process that's over stays over."""

    def __init__(self, mine, now):
        """<now>: the run's, for the once-a-day warnings."""
        self.mine, self.now = mine, now
        self.spared = False   # an instance was left in the range: a VMID the build can't have
        self.states = {}
        self.online = self.strangers = None

    def state(self, got):
        """Whether owner token <got>'s process runs: "live", "dead" or "unknown". Unlike an entry of run.json, one that
        can't be asked about never counts as over with time: a build run by hand has no time limit."""
        if got not in self.states:
            e = owner.owner_entry(got)
            mine = owner.owner_entry(self.mine)
            if (e["node"], e["proc"]) == (mine["node"], mine["proc"]):   # an earlier build of this very process
                self.states[got] = "dead"
            else:
                if e["node"] != pve.here() and self.online is None:
                    self.online = jobs.nodes_up()[0] or set()
                self.states[got] = jobs.verdict(e, self.online, stale=False)
        return self.states[got]

    def may_be_strangers(self):
        """Whether a job may run that writes no owner on what it makes: one of v0.14.0 or older, or any run.json can't
        tell about."""
        if self.strangers is None:
            try:
                entries = cluster.run_entries(again=True)
                dead, _ = jobs.look(entries)
                self.strangers = any(not e.get("owned") for e in entries if jobs.job_key(e) not in dead)
            except (OSError, ValueError):
                self.strangers = True
        return self.strangers

    def kept(self, got):
        """owner.why_kept for owner <got>."""
        known = got not in (None, owner.UNREADABLE_OWNER, self.mine)
        return owner.why_kept(got, self.mine, self.state(got) if known else None,
                              got is None and self.may_be_strangers())


    def in_doubt(self, got):
        """Whether the thing with owner <got>, left alone, is one that no clean-up will ever take unless something
        changes: its owner can't be read, or can't be asked about."""
        return got == owner.UNREADABLE_OWNER or self.states.get(got) == "unknown"

    def warn(self, key, text, log):
        """A ⚠️ once a day: a build's log alone tells nobody, and the node may be gone for good."""
        schedule.daily_warn("clean-up", f"leftover:{key}", self.now, f":warning: {config.LOG_PREFIX}: {text}", log)


def shown(name):
    """File name <name> for a log or a message: one that isn't UTF-8 has its odd bytes escaped."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def sweep_instances(node, infra, left, log):
    """The leftover instances on <node> in <infra>'s range destroyed. Each one's VMID is this build's (room.claim_vmid)
    before its owner is read for the last time and it goes: another build that found it too, or one that just made its
    own instance with that VMID, never has it destroyed under it. Then the VMID is anyone's again."""
    claimed = False
    for kind, what, destroy in (("qemu", "VM", instance.destroy_vm), ("lxc", "CT", instance.destroy_ct)):
        for vmid in instance.half_made(node, infra, kind):
            left.spared = True
            log.line(f"{what} {vmid} on {node} left alone: it's being created, or that was cut off (lock: create, no "
                     "tags), so whose it is can't be told; if nothing creates it, destroy it by hand")
        for vmid in instance.our_instances(node, infra, kind):
            try:
                cfg = pve.pvesh_json("get", f"/nodes/{node}/{kind}/{vmid}/config")
                made_by = owner.owner_in_note(cfg.get("description"))
                why = left.kept(made_by)
                if not why and not room.claim_vmid(vmid):
                    why = "another build has its VMID"
                if why:
                    left.spared = True
                    log.line(f"instance {what} {vmid} on {node} left alone: {why}")
                    if left.in_doubt(made_by):
                        left.warn(f"{node}:{vmid}", f"build instance {what} {vmid} on {node} (owner: {made_by}) isn't "
                                  f"cleaned up: {why}", log)
                    continue
                claimed = True
                log.line(f"leftover instance {what} {vmid} on {node}: destroying")
                destroy(node, vmid, log, made_by)
            except instance.NotOurs as e:   # it changed hands since, or is a copy of one
                left.spared = True
                log.line(f"instance {what} {vmid} on {node} left alone: {e}")
                if isinstance(e, instance.OtherName):
                    left.warn(f"{node}:{vmid}", f"{e}, so it's never cleaned up, on {node}. If it's a build instance "
                              "from before naming.instance_prefix was changed, destroy it by hand; if it's a copy you "
                              f"want, take its tag {instance.TAG} off", log)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if vmid in instance.our_instances(node, infra, kind):
                    raise
                log.line(f"leftover instance {what} {vmid} on {node}: gone meanwhile")
    if claimed:
        room.release_room("vmids")


def sweep_staging(node, staging, left, log):
    """What cut-off builds left in <staging> on <node> removed, so the space it holds counts as free. Raises OSError,
    ValueError, CalledProcessError or TimeoutExpired."""
    here = node == pve.here()
    if here:
        os.makedirs(staging, exist_ok=True)
        names = os.listdir(staging)
    else:
        q = shlex.quote(staging)
        # In base64: a name need not be UTF-8
        out = pve.run_on(node, ["bash", "-c", f"set -o pipefail; mkdir -p {q} && find {q} -mindepth 1 -maxdepth 1 "
                                              "-printf '%f\\0' | base64 -w0"], timeout=120)
        names = [os.fsdecode(x) for x in base64.b64decode(out).split(b"\0") if x]
    gone, doubt = [], []
    for f in sorted(names):
        got = owner.owner_of_dir(f)
        why = left.kept(got)
        if not why:
            gone.append(f)
        else:
            log.line(f"staging {shown(f)}{'' if here else ' on ' + node} left alone: {why}")
            if left.in_doubt(got):
                doubt.append(f"{shown(f)}: {why}")
    if doubt:
        left.warn(f"{node}:staging", f"in {staging} on {node}, not cleaned up: {'; '.join(doubt)}", log)
    for f in gone if here else ():
        path = os.path.join(staging, f)
        try:
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
        except FileNotFoundError:   # another build found it too
            continue
        log.line(f"leftover staging file {shown(f)}: removed")
    if gone and not here:
        pve.run_on(node, ["rm", "-rf", *(os.path.join(staging, f) for f in gone)], timeout=120)
        log.line(f"leftover staging files on {node}: {', '.join(map(shown, gone))}: removed")
