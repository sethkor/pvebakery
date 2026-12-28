"""pvebakery.pve: the cluster's commands: pvesh and its tasks, the online nodes, a node's storage content
and free space, the tools' paths, and a command here or on another node over the pinned root SSH.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import json
import os
import re
import shlex
import socket
import subprocess
import time

from pvebakery import config


def pvesh(*args, timeout=120):
    """Run pvesh; returns stdout. Raises CalledProcessError or TimeoutExpired."""
    return subprocess.run([config.PVESH, *args], check=True, capture_output=True, text=True, timeout=timeout).stdout


# A task's ID, UPID:<node>:<pid>:<pstart>:<start>:<type>:<id>:<user>: with <id> anything but a colon, a slash or white
# space, as Proxmox VE parses it (PVE::UPID::decode, 9.3.1): a data volume's reassign is `9001-scsi1>9002-scsi1`
UPID = re.compile(r"UPID:(?:[^:\s/]*:){7}")


def run_task(node, args, timeout, call=None):
    """Start a task-creating call (download-url, aplinfo) and wait until the task has ended; raises if it failed.

    Either way pvesh may behave: run the task in the foreground, printing its log and exiting non-zero on failure,
    or hand back the task's UPID at once. With a UPID in the output, poll that task's status until it stops, within
    the same time limit, and require exit status OK. A UPID it can't read raises: the task may still be running.
    <call>: makes the call in place of pvesh(), with the same arguments."""
    end = time.monotonic() + timeout
    out = (call or pvesh)(*args, timeout=timeout)
    upids = UPID.findall(out)
    if not upids:
        if "UPID:" in out:
            raise RuntimeError(f"a task started whose ID can't be read: {out.strip()[-200:]!r}")
        return
    path = f"/nodes/{node}/tasks/{upids[-1]}/status"
    while True:
        st = pvesh_json("get", path, timeout=max(1, end - time.monotonic()))   # each poll inside the same limit
        if st.get("status") == "stopped":
            if st.get("exitstatus") != "OK":
                raise RuntimeError(f"task {upids[-1]} ended: {st.get('exitstatus')}")
            return
        if time.monotonic() + config.TASK_POLL > end:
            raise RuntimeError(f"task {upids[-1]} still running after {timeout:.0f} s; the next run checks again")
        time.sleep(config.TASK_POLL)


def download_running(node, file):
    """True if <node> has a download task for <file> still running, e.g. one a timed-out earlier run left behind:
    starting another would fetch the same file twice (Proxmox writes to a temporary file and renames it, so it's
    harmless). Another download (an ISO by hand) doesn't count. Both download-url and aplinfo name their task's
    worker after the file: download-url `encode_text($filename)`, aplinfo `$template` (pve-storage
    API2/Storage/Status.pm, pve-manager API2/Nodes.pm). encode_text leaves [A-Za-z0-9._-]
    as it is, which covers both parents' file names; a name with anything else just doesn't match, which fails
    open: a second, harmless download."""
    tasks = pvesh_json("get", f"/nodes/{node}/tasks", "--source", "active", "--typefilter", "download")
    return any(t.get("type") == "download" and t.get("id") == file for t in tasks)


def pvesh_json(*args, timeout=120):
    return json.loads(pvesh(*args, "--output-format", "json", timeout=timeout))


def cluster_members():
    """{node: whether its cluster filesystem (pmxcfs) is with this node's}, for whether a job there may still run. Not
    online_nodes(): /nodes has a node as online only while its pvestatd sends figures, so one whose pvestatd hangs, or
    has just started, isn't, with its jobs still running. Here too a node can be down with its jobs running: for the
    seconds its pve-cluster service, or this node's, takes to restart (jobs.look waits for it). A node in no cluster lists
    itself alone."""
    return {n["name"]: bool(n.get("online")) for n in pvesh_json("get", "/cluster/status") if n.get("type") == "node"}


def online_nodes():
    """Cluster members Proxmox reports online; the rest are skipped and caught up by the next run. Whether a job may
    still run on one is for cluster_members() to say."""
    nodes = pvesh_json("get", "/nodes")
    return sorted(n["node"] for n in nodes if n.get("status") == "online"), \
        sorted(n["node"] for n in nodes if n.get("status") != "online")


def cached_files(node, content):
    """File names in STORAGE's <content>/ on <node> (volids look like <STORAGE>:import/<file>)."""
    vols = pvesh_json("get", f"/nodes/{node}/storage/{config.STORAGE}/content", "--content", content)
    return {v["volid"].split("/", 1)[1] for v in vols if v.get("volid", "").startswith(f"{config.STORAGE}:{content}/")}


def free_gib(node):
    st = pvesh_json("get", f"/nodes/{node}/storage/{config.STORAGE}/status")
    return int(st["avail"]) / 2**30


def free_mib(node):
    """The memory <node> has available, in MiB: Proxmox's own figure where it gives one, else total less used."""
    m = pvesh_json("get", f"/nodes/{node}/status")["memory"]
    return int(m["available"] if m.get("available") is not None else int(m["total"]) - int(m["used"])) // 2**20


# Driven from the runner node, as root, up to jobs.max_builds at a time (jobs.JobLock), on the build node (the
# infrastructure's preferredNode when it's up with room, else the runner): build instance from the cached parent, apt
# full-upgrade and every component's build then validate phases through the guest agent, seal, export the disk as a
# qcow2, then a test instance from that file runs every test phase. Only a tested image is published into STORAGE's
# import on this node; distribution copies it to the other nodes and applies the lifecycle.

QM = config.env("QM", "qm")
PVESM = config.env("PVESM", "pvesm")
QEMU_IMG = config.env("QEMU_IMG", "qemu-img")

PCT = config.env("PCT", "pct")
LXC_USERNSEXEC = config.env("LXC_USERNSEXEC", "lxc-usernsexec")
ZSTD = config.env("ZSTD", "zstd")


def run(argv, timeout=300, input=None):
    """A command on this node; returns stdout. Raises CalledProcessError or TimeoutExpired."""
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=timeout, input=input).stdout


def here():
    return os.environ.get("PVEBAKERY_NODE") or socket.gethostname().split(".")[0]


def tool(node, path):
    """A tool (QM, PCT…) as <node> runs it: its configured path here, its plain name on another node."""
    if node == here():
        return path
    return {config.PVESH: "pvesh", QM: "qm", PCT: "pct", PVESM: "pvesm", QEMU_IMG: "qemu-img",
            LXC_USERNSEXEC: "lxc-usernsexec", ZSTD: "zstd"}.get(path, path)


def run_on(node, argv, timeout=300, input=None):
    """run() on cluster node <node>: here, or as root over the nodes' pinned SSH (a build on the infrastructure's
    preferredNode). <argv>'s tool is named as that node runs it."""
    if node == here():
        return run(argv, timeout, input)
    return run(node_ssh(node, f"root@{node}", shlex.join([tool(node, argv[0]), *argv[1:]])), timeout, input)


# Nodes are our Regions: every published image goes to every online node's STORAGE import (a VM image) or
# :vztmpl (an LXC image), so HA can start a guest made from it anywhere; each recipe keeps its newest KEEP builds per
# node, each parent its newest KEEP builds.

SSH = config.env("SSH", "ssh")
PVE_NODES = config.env("PVE_NODES", "/etc/pve/nodes")


def node_ssh(node, *args):
    """Root SSH to another cluster node, pinned to the host key that node publishes in /etc/pve/nodes/<node>/
    ssh_known_hosts (RSA only)."""
    return [SSH, "-o", f"HostKeyAlias={node}", "-o", f"UserKnownHostsFile={PVE_NODES}/{node}/ssh_known_hosts",
            "-o", "GlobalKnownHostsFile=none", "-o", "StrictHostKeyChecking=yes",
            "-o", "HostKeyAlgorithms=rsa-sha2-512,rsa-sha2-256", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            *args]


def pvesh_group(node, *args, limit):
    """A call that does its work in pvesh's own process (a config set with an import: no task, no UPID), run on <node>
    itself under coreutils' timeout: at <limit> seconds pvesh and what it started (qemu-img) are stopped together
    (TERM, then KILL 15 s on), and the VM's config lock goes with pvesh. pvesh() can't do that: it kills only its own
    child, so qemu-img runs on, and for a VM on another node that child is only pvesh's ssh there, whose remote pvesh
    keeps the lock and may still finish the change. Raises CalledProcessError, or TimeoutExpired at the limit."""
    argv = ["timeout", "-k", "15", str(limit), tool(node, config.PVESH), *args]
    began = time.monotonic()
    try:
        run_on(node, argv, limit + 30)
    except subprocess.CalledProcessError as e:
        # timeout's 124: TERM sent at <limit>. Its KILL reaches timeout itself too: -9 here, 137 from a shell, and over
        # ssh the client's 255, as pvesh's own failure or a lost connection is: the limit's only once that has passed
        if e.returncode in (124, 137, -9) or (e.returncode == 255 and time.monotonic() - began >= limit):
            raise subprocess.TimeoutExpired(argv, limit) from None
        raise


def api_task(node, *args, timeout=600):
    """A task-starting API call on <node> (create, start, shutdown, config with an import), waited for."""
    run_task(node, args, timeout)
