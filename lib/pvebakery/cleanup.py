"""pvebakery.cleanup: what a build that was cut off (killed, its node gone down) left behind: its instances and its
staging directory, removed by the next build that comes by. Other builds may be running, so each thing's owner
(owner.py) is asked about first, and only what's surely left over goes.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import os
import shlex
import shutil
import subprocess

from pvebakery import cluster, instance, jobs, owner, pve, room


class Leftovers:
    """Tells what a cut-off build left from what a running one uses, for the build with owner token <mine>. What it
    asks the cluster is asked once: a process that's over stays over."""

    def __init__(self, mine):
        self.mine = mine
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
                    self.online = jobs.nodes_online() or set()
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


def sweep_instances(node, infra, left, log):
    """The leftover instances on <node> in <infra>'s range destroyed. Each one's VMID is this build's (room.claim_vmid)
    before its owner is read for the last time and it goes: another build that found it too, or one that just made its
    own instance with that VMID, never has it destroyed under it."""
    for kind, what, destroy in (("qemu", "VM", instance.destroy_vm), ("lxc", "CT", instance.destroy_ct)):
        for vmid in instance.our_instances(node, infra, kind):
            try:
                cfg = pve.pvesh_json("get", f"/nodes/{node}/{kind}/{vmid}/config")
                made_by = owner.owner_in_note(cfg.get("description"))
                why = left.kept(made_by)
                if not why and not room.claim_vmid(vmid):
                    why = "another build has its VMID"
                if why:
                    log.line(f"instance {what} {vmid} on {node} left alone: {why}")
                    continue
                log.line(f"leftover instance {what} {vmid} on {node}: destroying")
                destroy(node, vmid, log, made_by)
            except instance.NotOurs as e:   # it changed hands since
                log.line(f"instance {what} {vmid} on {node} left alone: {e}")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if vmid in instance.our_instances(node, infra, kind):
                    raise
                log.line(f"leftover instance {what} {vmid} on {node}: gone meanwhile")


def sweep_staging(node, staging, left, log):
    """What cut-off builds left in <staging> on <node> removed, so the space it holds counts as free. Raises OSError,
    CalledProcessError or TimeoutExpired."""
    here = node == pve.here()
    if here:
        os.makedirs(staging, exist_ok=True)
        names = os.listdir(staging)
    else:
        q = shlex.quote(staging)
        names = [x for x in pve.run_on(node, ["bash", "-c", f"mkdir -p {q} && find {q} -mindepth 1 -maxdepth 1 "
                                              "-printf '%f\\0'"], timeout=120).split("\0") if x]
    gone = []
    for f in sorted(names):
        why = left.kept(owner.owner_of_dir(f))
        if not why:
            gone.append(f)
        else:
            log.line(f"staging {f}{'' if here else ' on ' + node} left alone: {why}")
    for f in gone if here else ():
        path = os.path.join(staging, f)
        try:
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
        except FileNotFoundError:   # another build found it too
            continue
        log.line(f"leftover staging file {f}: removed")
    if gone and not here:
        pve.run_on(node, ["rm", "-rf", *(os.path.join(staging, f) for f in gone)], timeout=120)
        log.line(f"leftover staging files on {node}: {', '.join(gone)}: removed")
