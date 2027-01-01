#!/usr/bin/env python3
# stubpve's node: one Proxmox VE node (and, over the ssh stand-in, the others) as the image builder drives it. The same
# script answers as qm, pct, pvesh, pvesm, qemu-img, zstd, ssh, systemctl, systemd-run, lxc-usernsexec and the journal
# export hook (its name is st["audit_tool"]), by the name it was called as. State: $STUBPVE/node.json, read at each call
# and written back atomically; every call is appended to $STUBPVE/calls (a script argument as <script>).
#
# Names the code under test must agree on, each with a state key to change it:
#   image_storage  "pvebakery"            the dir storage for images (<id>:import, <id>:vztmpl)
#   disk_storage   "local-zfs"            zfspool storage for guests' disks; disk_pool its ZFS dataset ("rpool/data")
#   new_suffix     ".pvebakery-new"       a public file written into a guest goes to <path><suffix>, then is renamed
#   audit_tool     "pvebakery-vm-audit"   the journal export / prune command run on a guest's node
#   log_dir        "/rpool/pvebakery/log" what the export's messages name
#   extract_marker "etc/stubpve-image"    the file an image's extract leaves in a new root filesystem (the image's name)
# This node's name is $STUBPVE_NODE, else st["node"], else node1. stubpve/__init__.py installs and drives it; the
# state keys that inject failures are listed beside the code that reads them.
import base64
import fcntl
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

d = os.environ["STUBPVE"]
me = os.path.basename(sys.argv[0])
a = sys.argv[1:]
with open(os.path.join(d, "calls"), "a") as f:
    f.write(me + " " + " ".join(x if "\n" not in x else "<script>" for x in a) + "\n")
p = os.path.join(d, "node.json")
with open(p) as f:
    st = json.load(f)
node = os.environ.get("STUBPVE_NODE") or st.get("node", "node1")   # the node these commands run on
IMG = st.get("image_storage", "pvebakery")
DISK = st.get("disk_storage", "local-zfs")
DISK_POOL = st.get("disk_pool", "rpool/data")
NEW = st.get("new_suffix", ".pvebakery-new")
AUDIT = st.get("audit_tool", "pvebakery-vm-audit")
LOG_DIR = st.get("log_dir", "/rpool/pvebakery/log")
MARKER = st.get("extract_marker", "etc/stubpve-image")
vms = st.setdefault("vms", {})
cts = st.setdefault("cts", {})
def out(x):
    print(json.dumps(x))
def save():   # atomically: a pipe's two ends (tar | zstd) read and write it at once
    with open(p + f".{os.getpid()}", "w") as f:
        json.dump(st, f)
    os.replace(p + f".{os.getpid()}", p)
def taken(v):   # like Proxmox: no create over a VMID any guest on any node has
    if v in vms or v in cts or any(str(o["vmid"]) == v for o in st.get("others", [])):
        print(f"unable to create VM {v}: it already exists", file=sys.stderr)
        sys.exit(255)
def config_lock(v):   # as Proxmox: refused while another process (an import_hang) holds VM <v>'s config lock
    with open(os.path.join(d, f"lock-{v}"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"can't lock file '/var/lock/qemu-server/lock-{v}.conf' - got timeout", file=sys.stderr)
            sys.exit(255)
def cgroup(v, only=None):
    # cgroup_dir (a directory; none: no cgroup files): container <v>'s limits as its start or a config set leaves them
    # (cores at once: pvestatd's pass), 4 CPUs on the node. cgroup_stuck: files a set doesn't change. <only>: the
    # files a set that then failed had written. What it uses is
    # written at its start, for a test to change: 100 MiB in use, 50 MiB of page cache, no swap.
    root = st.get("cgroup_dir")
    if not root:
        return
    x, dr = cts[str(v)], os.path.join(root, "lxc", str(v))
    files = {"cpu.weight": min(int(x["cfg"].get("cpuunits", 100)), 10000),
             "memory.max": int(x["cfg"].get("memory", 512)) * 2**20,
             "memory.high": int(x["cfg"].get("memory", 512)) * 1016 * 2**10,
             "memory.swap.max": int(x["cfg"].get("swap", 512)) * 2**20,
             "cpuset.cpus.effective": f"0-{min(int(x['cfg'].get('cores', 4)), 4) - 1}"}
    if not os.path.isdir(dr):
        os.makedirs(dr)
        with open(os.path.join(root, "cpuset.cpus.effective"), "w") as f:
            f.write("0-3\n")
        files.update({"memory.current": 150 * 2**20, "memory.swap.current": 0,
                      "memory.stat": f"anon {100 * 2**20}\nactive_file {20 * 2**20}\ninactive_file {30 * 2**20}"})
    else:
        files = {k: f for k, f in files.items() if k not in st.get("cgroup_stuck", []) and (not only or k in only)}
    for k, text in files.items():
        with open(os.path.join(dr, k), "w") as f:
            f.write(f"{text}\n")
def refuse(v, key, cmd=None):
    # refuse: {vmid: {key: n}}: <cmd> (default: the key) refused n more times (-1: always), as while frozen. Keys:
    # guest-exec, guest-exec-status (the API, and qm's start), qm-write-status / qm-register-status (qm guest exec's
    # own status poll for a file or the registration, after the command ran).
    r = st.get("refuse", {}).get(str(v), {})
    if not r.get(key):
        return
    r[key] -= r[key] > 0
    st.setdefault("refused", []).append(f"{v} {key}")
    save()
    print(f"Agent error: Command {cmd or key} has been disabled: the command is not allowed", file=sys.stderr)
    sys.exit(255)
def importing(v, on, guests=vms, disk="vm"):
    # create_hang: seconds a new VM's import takes, as in Proxmox: qm or pvesh only waits for the task, a process with a
    # session of its own (fork_worker). Until the disk is there the config has only `lock: create`. A TERM to qm or
    # pvesh is passed on to the task's process group, and the task then frees the disk and removes the config. When qm
    # or pvesh is killed instead, the task's next progress line kills it (SIGPIPE) and its qemu-img, here a sleep that
    # holds the lock file "importing", runs on. create_stuck: the task ignores the TERM. A container's (cts,
    # "subvol") is the same, with pct and tar.
    secs = st.get("create_hang")
    if not secs:
        return
    guests[v] = {"name": f"VM {v}", "tags": "", "status": "stopped", "node": on, "cfg": {"lock": "create"}}
    vol = f"{DISK}:{disk}-{v}-disk-0"
    st.setdefault("strays", {}).setdefault(on, []).append(vol)
    save()
    r, w = os.pipe()
    task = os.fork()
    if not task:
        def aborted(*_):
            raise InterruptedError
        os.setsid()
        signal.signal(signal.SIGTERM, signal.SIG_IGN if st.get("create_stuck") else aborted)
        os.close(r)
        child = None
        try:
            with open(os.path.join(d, "importing"), "w") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                child = subprocess.Popen(["sleep", str(secs)], pass_fds=[f.fileno()], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while child.poll() is None:
                time.sleep(0.1)
                os.write(w, b".")
            os._exit(0)
        except InterruptedError:
            if child:
                child.kill()
                child.wait()
            guests.pop(v)
            st["strays"][on].remove(vol)
            save()
        finally:   # BrokenPipeError: nobody reads its progress any more
            os._exit(1)
    os.close(w)
    signal.signal(signal.SIGTERM, lambda *_: os.killpg(task, signal.SIGTERM))
    while os.read(r, 4096):
        pass
    os.close(r)
    if os.waitpid(task, 0)[1]:
        print("received interrupt", file=sys.stderr)
        sys.exit(255)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    guests.pop(v)
    st["strays"][on].remove(vol)


# What a script run in an instance (through the guest agent, or pct exec) answers: (exit code, stdout, hang).
def run_script(name, script):
    st.setdefault("scripts", []).append([name, script])
    if st.get("sigterm_on") and st["sigterm_on"] in script:   # systemd stopping the run mid-step
        save()
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(5)
    if True:
        # "fail": substrings; "<build|test>|<substring>" fails only on that kind of instance
        kind = name.rsplit("-", 1)[-1]
        code = 1 if any((x.split("|", 1)[1] if "|" in x else x) in script and ("|" not in x or x.split("|")[0] == kind)
                        for x in st.get("fail", [])) else 0
        # "codes": {substring: exit code}: a script holding it exits so (137: killed by SIGKILL, as out of memory)
        code = next((c for x, c in st.get("codes", {}).items() if x in script), code)
        if "sha256sum | gzip -9 | base64" in script:   # the baseline: two files' sums, gzip'd, base64
            sums = gzip.compress(st.get("baseline_sums", "aaaa  /usr/bin/bash\nbbbb  /etc/hostname-not\n").encode())
            meta = gzip.compress(st.get("baseline_meta", "f 755 0 0\0/usr/bin/bash\0\0f 644 0 0\0/etc/hostname-not\0\0"
                                        "d 755 0 0\0/etc/cloud/cloud.cfg.d\0\0l 777 0 0\0/etc/x.service\0/var/x\0"
                                        "f 600 0 0\0/etc/ssh/ssh_host_rsa_key\0\0"
                                        ).encode("utf-8", "surrogateescape"))
            outd = base64.b64encode(sums).decode() + "\n" + base64.b64encode(meta).decode() + "\n"
        else:
            outd = None
        reads = dict(st.get("files", {}), **st.get("reads", {}))   # a guest file read back: `cat '<path>'`
        for rp, text in reads.items():
            if f"\ncat '{rp}'" in script:
                outd = text
            if f"\nstat -c %.9Y '{rp}' && cat '{rp}'" in script:   # a file's mtime (guest clock), then the file
                outd = f"{st.get('mtimes', {}).get(rp, 2000.5)}\n" + text
        if "\ndate +%s.%N\n" in script:
            outd = f"{st.get('guest_now', 1000.25)}\n"
        if any(f"\nstat -c %.9Y '{rp}'" in script for rp in st.get("missing", [])):
            code = 1
        if "dpkg -S" in script:   # the config dir's owner check: none by default; dpkg_owned: "pkg: path" lines
            if st.get("no_dpkg"):
                code = 3
            elif st.get("dpkg_error"):
                code = 4
            elif st.get("dpkg_owned"):
                code, outd = 5, st["dpkg_owned"]
        if "apt-cache madison" in script:   # what this instance's apt offers: by default, every fix in the index
            outd = st.get("madison", " bash | 5.2.37-2+deb13u1 | http://deb.debian.org/debian-security "
                                     "trixie-security/main amd64 Packages\n bash | 5.2.37-2 | http://deb.debian.org/"
                                     "debian trixie/main amd64 Packages\n")
        if "oscap oval eval" in script:   # oval_out: the Ubuntu OVAL scan's extract (integrity.OVAL_EXTRACT's lines)
            outd = st.get("oval_out", "oval 2026-12-09T23:11:00 noble 1901 3\n"
                                      "usn USN-8891-1 free CVE-2026-96889:medium:L\n"
                                      "usn USN-6673-3 free CVE-2024-26130:high:N,CVE-2026-96889:medium:L\n"
                                      "usn USN-6784-1 pro CVE-2024-31755:critical:N\nend 3\n")
        if "updateinfo list --security --with-cve" in script:   # updateinfo_out: the rocky-updateinfo scan's lines
            outd = st.get("updateinfo_out", "updateinfo 812\n"
                                             "RLSA-2026:301  Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                                             "RHSA-2026:301  Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                                             "CC-BY-4.0      Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                                             "CVE-2026-3333  Important/Sec. openssl-libs-1:3.5.1-4.el10_1.x86_64\n"
                                             "CVE-2026-4444  Low/Sec.       curl-8.12.1-2.el10_1.x86_64\nend\n")
        if "/lib/apk/db/installed" in script and "/etc/alpine-release" in script:   # apk_scan_out: alpine-secdb's
            outd = st.get("apk_scan_out", "")   # list: the test sets it (the stub runs from a copy, away from fixtures)
        if "/^V:/ { print p" in script:   # apk_packages: APK_PACKAGE_LIST's answer
            outd = st.get("apk_packages", "bash 5.3.3-r1\npython3 3.12.13-r0\n")
        if "rpm -qa --qf '%{NAME} %|EPOCH?" in script:   # rpm_packages: RPM_PACKAGE_LIST's answer
            outd = st.get("rpm_packages", "bash 5.2.26-6.el10\npython3 3.12.11-2.el10\n")
        outd = outd or (st.get("packages", "base-files 13.8\nbash 5.2.37-2\n") if "dpkg-query" in script else
                st.get("cve_out", "CVE-2026-0001 libfoo (fixed, high urgency)\n"
                                  "CVE-2026-0002 libbar (remotely exploitable, fixed)\n")   # cve_out: debsecan's output
                if "debsecan" in script else "ran\n")
        if code and "fail_out" in st:   # fail_out: a failing script's stdout (where apt's dpkg errors go)
            outd = st["fail_out"]
        # Instance.exec_large: the script's stdout into a file in the instance (kept here, base64, by its path), which
        # answers with its size and sha256; then reads of it, `tail -c +<from> '<path>' | head -c <n> | base64 -w0`,
        # and its removal. read_fault: {"cut"|"flip"|"fail"|"garbage": <read's index, from 0>}: that read comes back a
        # byte short, with one byte changed, exits 1, or isn't base64. Every read is listed in "reads_large" as
        # [path, from, n].
        large = re.search(r"\no='([^']+)'\n", script)
        if large and 'bash "$s" >> "$o"' in script:
            data = (outd if code == 0 else "").encode("utf-8", "surrogateescape")
            st.setdefault("large_files", {})[large.group(1)] = base64.b64encode(data).decode()
            outd = f"{len(data)} {hashlib.sha256(data).hexdigest()}\n" if code == 0 else ""
        read = re.search(r"tail -c \+([0-9]+) '([^']+)' \| head -c ([0-9]+) \| base64 -w0", script)
        if read:
            start, rp, n = int(read.group(1)), read.group(2), int(read.group(3))
            reads_large = st.setdefault("reads_large", [])
            part = bytearray(base64.b64decode(st.get("large_files", {}).get(rp, ""))[start - 1:start - 1 + n])
            fault = st.get("read_fault", {})
            if fault.get("cut") == len(reads_large):
                part = part[:-1]
            if fault.get("flip") == len(reads_large) and part:
                part[0] ^= 1
            reads_large.append([rp, start, n])
            outd = base64.b64encode(bytes(part)).decode()
            if fault.get("garbage") == len(reads_large) - 1:
                outd = "not base64!"
            if fault.get("fail") == len(reads_large) - 1:
                code = 1
        removed = re.search(r"\brm -f '([^']+)'\n", script)
        if removed and removed.group(1) in st.get("large_files", {}):
            st["large_files"].pop(removed.group(1))
            st.setdefault("large_removed", []).append(removed.group(1))
        hang = any(x in script for x in st.get("hang", []))   # a step that never finishes
        return code, outd, hang

if me == "pct":
    v = a[1] if len(a) > 1 else ""
    if a[0] == "create":
        opts = dict(zip(a[3::2], a[4::2]))
        taken(v)
        if st.get("pct_create_fail"):
            print("unable to create CT - no space", file=sys.stderr)
            sys.exit(255)
        importing(v, node, cts, "subvol")
        os.makedirs(os.path.join(d, f"disk-subvol-{v}-disk-0", "etc", "cron.d"), exist_ok=True)   # the image's tree
        cts[v] = {"name": opts["--hostname"], "tags": opts["--tags"], "status": "stopped", "source": a[2],
                  "description": opts.get("--description", "") + "\n",
                  "rootfs": f"{DISK}:subvol-{v}-disk-0,size={opts['--rootfs'].split(':')[1]}G"}
    elif a[0] == "start":
        cts[v]["status"] = "running"
    elif a[0] == "reboot":
        st["reboots"] = st.get("reboots", 0) + 1
    elif a[0] in ("shutdown", "stop"):
        if (v not in cts or cts[v]["status"] == "stopped") and a[0] == "stop":
            sys.exit(2)
        cts[v]["status"] = "stopped"
    elif a[0] == "destroy":
        cts.pop(v)
    elif a[0] == "exec":   # pct exec <vmid> -- ...: the script (or a secret) on stdin
        data = sys.stdin.read()
        if cts[v]["status"] != "running":   # like pct: exec needs a running container
            print(f"CT {v} not running", file=sys.stderr)
            sys.exit(255)
        if "cat > '" in a[-1]:   # write_file: a secret, never an argument
            fp = a[-1].rsplit("cat > '", 1)[1].split("'")[0]
            st.setdefault("files", {})[fp.removesuffix(NEW)] = data
            save()
            sys.exit(0)
        code, outd, hang = run_script(cts[v]["name"], data)
        save()
        if hang:
            time.sleep(30)
        sys.stdout.write(outd or "")
        sys.stderr.write(st.get("err", "boom\n") if code else "")
        sys.exit(code)
    save()
elif me == "lxc-usernsexec":   # -m u:… -m g:… -- <command>: as the container's mapped root
    cmd = a[a.index("--") + 1:]
    st.setdefault("mapped", []).append(" ".join(cmd))
    save()
    if cmd[0] == "tar" and "-tf" in cmd:   # restore_etc's listing of the image: image_names, one per line
        sys.stdin.read()
        sys.stdout.write(st.get("image_names", "./\n./etc/\n./etc/crontab\n./etc/cron.d/\n./etc/cron.d/e2scrub_all\n"
                                               "./etc/cron.d/sub/\n./etc/cron.d/sub/x\n./etc/cron.daily/apt\n"
                                               "./etc/shadow\n./etc/shadow-\n"))
        sys.exit(0)
    if cmd[0] == "tar" and "-xOf" in cmd:   # restore_etc's look at the image's /etc/shadow: image_shadow
        sys.stdin.read()
        sys.stdout.write(st.get("image_shadow", "root:*:20803:0:99999:7:::\ndaemon:*:20803:0:99999:7:::\n"))
        sys.exit(0)
    if cmd[0] == "tar" and "--no-recursion" in cmd:   # restore_etc's extract: the names after --, into -C's tree
        sys.stdin.read()
        st.setdefault("cron_restored", []).append([cmd[cmd.index("-C") + 1], cmd[cmd.index("--") + 1:]])
        save()
        if st.get("cron_fail") and st["cron_fail"] in cmd[cmd.index("-C") + 1]:   # a substring of the root
            print("tar: ./etc/crontab: Cannot open: Permission denied", file=sys.stderr)
            sys.exit(2)
        sys.exit(0)
    if cmd[0] == "tar":
        if st.get("tar_fail"):
            print("tar: ./etc: Cannot open: Permission denied", file=sys.stderr)
            sys.exit(2)
        sys.stdout.write("TAR of " + cmd[cmd.index("-C") + 1])
    else:
        sys.exit(subprocess.run(cmd, check=False).returncode)
elif me == "zstd":
    sys.stdout.write("ZSTD(" + sys.stdin.read() + ")")
elif me == "systemd-run":
    st.setdefault("systemd_run", []).append(a)
    save()
    sys.exit(st.get("apply_rc", 0) if "--wait" in a else 0)   # --wait: the unit's own exit code
if me == AUDIT:   # the journal export hook and its prune, on the guest's node
    st.setdefault("journals", []).append(a)
    save()
    if a[0] == "--export-journal":
        if st.get("journal_fail"):
            print(st["journal_fail"], file=sys.stderr)
            sys.exit(1)
        print(f"journal of {a[1]} exported to {LOG_DIR}/guests/{a[2]}/{a[3]}.journal.tar.zst "
              "(4096 bytes of tar, 512 compressed)")
    elif st.get("prune_fail"):
        print(f"{AUDIT}: prune-journals: PermissionError: denied", file=sys.stderr)
        sys.exit(1)
    else:
        print(f"journals: 0 older than 90 days deleted under {LOG_DIR}/guests")
    sys.exit(0)
if me == "systemctl":
    if a == ["is-system-running"]:
        print(st.get("system", "running"))
        sys.exit(0)
    st.setdefault("started", []).append(a[-1])
    save()
    sys.exit(0)
if me == "qm":
    v = a[1] if len(a) > 1 else ""
    via = st.pop("via", None)   # run over ssh on that node (a build on the preferredNode)
    if a[0] == "create":
        opts = dict(zip(a[2::2], a[3::2]))
        taken(v)
        importing(v, via or node)
        # like Proxmox: the imported disk has its source's size (the parent 3G, our export the recipe's 4G)
        size = 4 if "staging" in opts["--scsi0"] else 3
        vms[v] = {"name": opts["--name"], "tags": opts["--tags"], "status": "stopped", "scsi0": opts["--scsi0"],
                  "description": opts.get("--description", "") + "\n", "size": size, **({"node": via} if via else {})}
    elif a[0] == "disk" and a[1] == "resize":
        v, want = a[2], int(a[4].rstrip("G"))
        if want <= vms[v]["size"]:
            print("disk is already at specified size", file=sys.stderr)
            sys.exit(255)
        vms[v]["size"] = want
    elif a[0] == "reboot":
        st["reboots"] = st.get("reboots", 0) + 1
    elif a[0] == "snapshot":
        if st.get("snapshot_fail"):
            print("snapshot feature is not available", file=sys.stderr)
            sys.exit(255)
        vms[v].setdefault("snapshots", []).append(a[2])
    elif a[0] == "rollback":   # like Proxmox: a rollback stops a running VM and leaves it stopped
        assert a[2] in vms[v].get("snapshots", []), "rollback to a snapshot that was never taken"
        vms[v]["status"] = "stopped"
    elif a[0] == "start":
        vms[v]["status"] = "running"
    elif a[0] in ("shutdown", "stop"):
        if (v not in vms or vms[v]["status"] == "stopped") and a[0] == "stop":
            sys.exit(2)
        vms[v]["status"] = "stopped"
    elif a[0] == "destroy":
        if vms[v].get("status") == "running":   # like Proxmox: a running VM is stopped first
            print(f"VM {v} is running - destroy failed", file=sys.stderr)
            sys.exit(255)
        vms.pop(v)
    elif a[0] == "agent":
        if st.get("agent_dead"):
            sys.exit(1)
    elif a[0] == "guest" and a[1] == "exec" and refuse(a[2], "guest-exec"):
        pass
    elif a[0] == "guest" and a[1] == "exec" and "cat > " not in a[-1]:   # a command fed on stdin: the registration
        st.setdefault("piped", []).append({"vmid": a[2], "argv": a[a.index("--") + 1:], "stdin": sys.stdin.read()})
        refuse(a[2], "qm-register-status", "guest-exec-status")   # qm's own status poll, after the command started
        code = st.get("pipe_exit", 0)
        print(json.dumps({"exitcode": code, "exited": 1, "err-data": "register: a job is running\n" if code else ""}))
    elif a[0] == "guest" and a[1] == "exec":   # qm guest exec <vmid> --pass-stdin 1 ... -- sh -c '... cat > PATH'
        path = a[-1].rsplit("cat > ", 1)[1].split()[0].rstrip("'")
        public = path.endswith(NEW)
        path = path[:-len(NEW)] if public else path
        st.setdefault("files", {})[path] = sys.stdin.read()
        st.setdefault("modes", {})[path] = "644" if public and "chmod 644" in a[-1] and "umask 022" in a[-1] else "600"
        refuse(a[2], "qm-write-status", "guest-exec-status")
        print(json.dumps({"exitcode": 0, "exited": 1}))
    save()
elif me == "ssh":
    host = a[-2].split("@")[1]
    cmd = a[-1]
    if host in st.get("unreachable", []):
        print("ssh: connect: no route", file=sys.stderr)
        sys.exit(255)
    if cmd.startswith("cat ") and cmd.endswith("/current/VERSION 2>/dev/null || echo none"):   # its release (probe)
        print(st.get("releases", {}).get(host, "none"))
        sys.exit(0)
    root = os.path.join(d, "nodes", host, "import")
    os.makedirs(root, exist_ok=True)
    cmd = cmd.replace(st["import_dir"], root)
    if st.get("vztmpl_dir"):
        os.makedirs(os.path.join(d, "nodes", host, "vztmpl"), exist_ok=True)
        cmd = cmd.replace(st["vztmpl_dir"], os.path.join(d, "nodes", host, "vztmpl"))
    if st.get("lib_dir"):
        cmd = cmd.replace(st["lib_dir"], os.path.join(d, "nodes", host, "lib"))
    if st.get("snippets_dir"):
        cmd = cmd.replace(st["snippets_dir"], os.path.join(d, "nodes", host, "snippets"))
    if " && ls -1 " in cmd:   # mkdir -p DIR && ls -1 DIR
        dr = cmd.split(" && ls -1 ")[1]
        os.makedirs(dr, exist_ok=True)
        print("\n".join(sorted(os.listdir(dr))))
        st.setdefault("ssh", []).append(host + " " + cmd)
        save()
        sys.exit(0)
    w = shlex.split(cmd)
    if w[0] == "/bin/bash" and "lxc-usernsexec" in w[2]:   # a refresh's EXTRACT: the image into a new rootfs
        st.setdefault("extracted", []).append([host, os.path.basename(w[4]), os.path.basename(w[5])])
        if st.get("extract_fail"):
            save()
            print("tar: ./usr: Cannot write: No space left on device", file=sys.stderr)
            sys.exit(2)
        assert os.path.isdir(w[5]) and not os.listdir(w[5]), "only into a new, empty dataset"
        os.makedirs(os.path.join(w[5], "etc", "ssh"))
        with open(os.path.join(w[5], *MARKER.split("/")), "w") as f:
            f.write(os.path.basename(w[4]))
        open(os.path.join(w[5], "etc", "machine-id"), "w").close()   # the seal's empty one
        for rel, body in st.get("image_files", {}).items():   # more of the image: a file's text, or ["link", target]
            os.makedirs(os.path.dirname(os.path.join(w[5], rel)), exist_ok=True)
            if isinstance(body, list):
                os.symlink(body[1], os.path.join(w[5], rel))
            else:
                with open(os.path.join(w[5], rel), "w") as f:
                    f.write(body)
        save()
        sys.exit(0)
    if w[0] == "/bin/bash" and w[1] == "-c" and len(w) == 5 and w[3].endswith(".sh"):   # a launchHook
        st.setdefault("scripts", []).append([f"{host}:hook", f"{w[3]} {w[4]}"])
        st.setdefault("hooks", []).append([host, w[3], w[4], w[2]])
        save()
        if st.get("hook_fail"):
            print(st.get("hook_out", "launch hook: started"), flush=True)
            print(st["hook_fail"], file=sys.stderr)
            sys.exit(1)
        print(f"launch hook ran for CT {w[4]}")
        sys.exit(0)
    if w[:2] == ["pvesm", "free"]:   # on that node: its dataset gone
        vols = st.setdefault("vols", {}).setdefault(host, [])
        name = w[2].split(":", 1)[1]
        if name not in vols:
            print(f"zfs error: cannot open '{DISK_POOL}/{name}': dataset does not exist", file=sys.stderr)
            sys.exit(255)
        vols.remove(name)
        shutil.rmtree(os.path.join(d, "disk-" + name), ignore_errors=True)
        st.setdefault("freed", []).append([host, w[2]])
        save()
        sys.exit(0)
    if w[:2] == ["timeout", "--foreground"]:   # coreutils' own, over that node's qm, pct or pvesh: a new guest's create
        if w[5] == "qm" and host != node:
            st["via"] = host
        save()
        os.execv(shutil.which("timeout"), [*w[:5], os.path.join(d, w[5]), *w[6:]])
    if os.path.basename(w[0]) in ("qm", "pct", "pvesm", "lxc-usernsexec", AUDIT, "qemu-img"):
        w[0] = os.path.basename(w[0])   # a command on that node: the fake, with the same stdin
        if w[0] == "qm" and host != node:
            st["via"] = host
        save()
        if host in st.get("lost_at", {}) and st["lost_at"][host] in cmd:   # the node goes away here
            st["nodes"][host] = "offline"
            save()
            print(f"ssh: connect to host {host} port 22: No route to host", file=sys.stderr)
            sys.exit(255)
        os.execv(os.path.join(d, w[0]), [w[0]] + w[1:])
    if w[0] == "timeout":   # coreutils' own, over that node's pvesh
        assert w[4] == "pvesh", w
        os.execv(shutil.which("timeout"), [*w[:4], os.path.join(d, "pvesh"), *w[5:]])
    if w[0] in ("test", "realpath", "stat", "bash"):   # the real one, on "that node": this one's files
        if w[0] == "bash":   # an LXC export's pipeline names its tools as a node runs them: the fakes here
            w[2] = w[2].replace("lxc-usernsexec ", os.path.join(d, "lxc-usernsexec") + " ").replace(
                "| zstd ", "| " + os.path.join(d, "zstd") + " ")
        os.execv(shutil.which(w[0]), w)
    if w == ["cat", w[-1]] and len(w) == 2:   # the build node's image copied back
        with open(w[1], "rb") as f:
            data = f.read()
        sys.stdout.buffer.write(data + (b"x" if host in st.get("corrupt_back", []) else b""))
        st.setdefault("ssh", []).append(host + " " + cmd)
        save()
        sys.exit(0)
    if w[0] == "cat" and st.get("sigterm_copy"):   # systemd stopping the run while it copies
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(5)
    if w[0] == "cat":
        data = sys.stdin.buffer.read()
        if host in st.get("corrupt", []):
            data += b"x"
        if host in st.get("cat_fail", []):   # the connection drops partway: half a .part, then an error
            with open(w[2], "wb") as f:
                f.write(data[:len(data) // 2])
            st.setdefault("ssh", []).append(host + " " + cmd)
            save()
            print("client_loop: send disconnect: Broken pipe", file=sys.stderr)
            sys.exit(255)
        with open(w[2], "wb") as f:
            f.write(data)
    elif w[0] in ("sha512sum", "sha256sum") and host in st.get("bad_sum", []):   # a hash tool printing no digest
        print("garbage  " + w[1])
    elif w[0] == "sha512sum":
        with open(w[1], "rb") as f:
            print(hashlib.sha512(f.read()).hexdigest() + "  " + w[1])
    elif w[0] == "sha256sum":
        with open(w[1], "rb") as f:
            print(hashlib.sha256(f.read()).hexdigest() + "  " + w[1])
    elif w[:2] == ["rm", "-rf"]:   # a build's staging directory, or what a cut-off one left
        for x in w[2:]:
            shutil.rmtree(x) if os.path.isdir(x) else os.path.lexists(x) and os.remove(x)
    elif w[0] == "rm":
        if os.path.exists(w[2]):
            os.remove(w[2])
    elif w[0] == "mv":
        os.replace(w[2], w[3])
    elif w[:2] == ["mkdir", "-p"]:   # an archive's baseline directory, before its copy
        os.makedirs(w[2], exist_ok=True)
    st.setdefault("ssh", []).append(host + " " + cmd)
    save()
elif me == "pvesm" and a[1].startswith(f"{IMG}:vztmpl/"):
    print(os.path.join(st.get("vztmpl_dir", d), a[1].split("/", 1)[1]))
elif me == "pvesm":
    disk = os.path.join(d, "disk-" + a[1].split(":")[1])
    if "subvol-" in disk:   # a container's root filesystem: a mounted dataset
        os.makedirs(disk, exist_ok=True)
    else:
        with open(disk, "w") as f:
            f.write("RAW")
    print(disk)
elif me == "qemu-img":
    with open(a[-1], "w") as f:
        f.write("QCOW2 image from " + a[-2])
elif me == "pvesh":
    path = a[1]
    gp = path.split("/")

    def strays(storage, n, v):
        """Volumes named for guest <v> that no config names: "strays", {node: [volume id, ...]}."""
        return [{"volid": x} for x in st.get("strays", {}).get(n, []) if x.startswith(storage and storage + ":")
                and f"-{v}-" in x]
    if len(gp) > 4 and gp[1] == "nodes" and gp[3] == "qemu" and gp[4] in vms:   # only a guest's own node answers
        x = vms[gp[4]]
        if x.get("node_down"):
            print(f"hostname lookup '{gp[2]}' failed - no route to host", file=sys.stderr)
            sys.exit(2)
        if gp[2] != x.get("moved_to", x.get("node", node)):
            print(f"Configuration file 'nodes/{gp[2]}/qemu-server/{gp[4]}.conf' does not exist", file=sys.stderr)
            sys.exit(2)
    if a[0] == "get" and path == "/cluster/resources":
        out([{"type": "qemu", "vmid": int(k), "node": x.get("moved_to", x.get("node", node)), "tags": x["tags"],
              "name": x["name"], "status": "unknown" if x.get("node_down") else x.get("status")}
             for k, x in vms.items()]
            + [{"type": "lxc", "vmid": int(k), "node": x.get("node", node), "tags": x["tags"], "name": x["name"],
                "status": x["status"]} for k, x in cts.items()] + st.get("others", []))
    elif len(gp) > 4 and gp[3] == "lxc" and a[0] == "get" and path.endswith("/config"):
        x = cts.get(gp[4]) or next(({"tags": o.get("tags", ""), "name": o.get("name", ""),
                                     "description": o.get("description", "")}
                                    for o in st.get("others", []) if str(o["vmid"]) == gp[4]), None)
        out(x["cfg"] if "cfg" in x else {"rootfs": x.get("rootfs", ""), "tags": x["tags"],
                                       "hostname": x.get("name", ""), "description": x.get("description", "")})
    elif len(gp) > 4 and gp[3] == "lxc" and a[0] == "get" and path.endswith("/status/current"):
        out({k: cts[gp[4]][k] for k in ("status", "uptime") if k in cts[gp[4]]})
    # ---- containers through the API: made with Proxmox's three host keys in the new root filesystem
    elif a[0] == "create" and path.endswith("/lxc") and path.count("/") == 3:
        if st.get("ct_create_fail"):
            print("unable to create CT - no space", file=sys.stderr)
            sys.exit(255)
        opts = dict(zip(a[2::2], a[3::2]))
        v = opts["--vmid"]
        importing(v, path.split("/")[2], cts, "subvol")
        rootfs = os.path.join(d, f"disk-subvol-{v}-disk-0")
        os.makedirs(os.path.join(rootfs, "etc", "ssh"))
        os.makedirs(os.path.join(rootfs, "etc", "cron.d"))
        for t in ("rsa", "ecdsa", "ed25519"):
            for x in ("", ".pub"):
                with open(os.path.join(rootfs, "etc", "ssh", f"ssh_host_{t}_key{x}"), "w") as f:
                    f.write("PROXMOX\n")
        for rel, target in st.get("plant", {}).items():   # what a compromised build could leave in its image
            os.makedirs(os.path.dirname(os.path.join(rootfs, rel)), exist_ok=True)
            if os.path.isdir(os.path.join(rootfs, rel)) and not os.path.islink(os.path.join(rootfs, rel)):
                shutil.rmtree(os.path.join(rootfs, rel))
            elif os.path.lexists(os.path.join(rootfs, rel)):
                os.remove(os.path.join(rootfs, rel))
            os.symlink(target, os.path.join(rootfs, rel))
        cfg = {"rootfs": f"{DISK}:subvol-{v}-disk-0,size={opts['--rootfs'].split(':')[1]}G",
               "tags": opts["--tags"], "net0": opts["--net0"], "description": opts["--description"],
               "onboot": opts["--onboot"], "hostname": opts["--hostname"], "memory": int(opts["--memory"]),
               "cores": int(opts["--cores"])}
        if "--cpuunits" in opts:
            cfg["cpuunits"] = int(opts["--cpuunits"])
        if "--swap" in opts:   # none: Proxmox's default 512, which template_drift reads for a missing line
            cfg["swap"] = int(opts["--swap"])
        vols = st.setdefault("vols", {}).setdefault(path.split("/")[2], [])
        vols.append(f"subvol-{v}-disk-0")
        if "--mp1" in opts:   # as Proxmox names it: the next disk, its size from the request
            size, rest = opts["--mp1"].split(":", 1)[1].split(",", 1)
            cfg["mp1"] = f"{DISK}:subvol-{v}-disk-1,{rest},size={size}G"
            vols.append(f"subvol-{v}-disk-1")
        cts[v] = {"name": opts["--hostname"], "tags": opts["--tags"], "status": "stopped", "node": path.split("/")[2],
                  "image": opts["--ostemplate"], "cfg": cfg}
        save()
    elif len(gp) > 4 and gp[3] == "lxc" and a[0] == "set" and path.endswith("/config"):
        opts = dict(zip(a[2::2], a[3::2]))
        c = cts[gp[4]]
        if st.get("ct_set_ok") is not None:   # ct_set_ok: n more sets of a container's config, then refused
            if st["ct_set_ok"] == 0:
                print("CT is locked (backup)", file=sys.stderr)
                sys.exit(255)
            st["ct_set_ok"] -= 1
        # As Proxmox (AbstractConfig's cleanup_pending): a value the config already has is dropped, so it never reaches
        # the cgroup; cpuunits writes cpu.weight, memory memory.high and memory.max. cores is pvestatd's, from the
        # config, at every pass
        if "--cpuunits" in opts:   # as Proxmox: a weight above cgroup v2's highest is set as that
            opts["--cpuunits"] = str(min(int(opts["--cpuunits"]), 10000))
        new = {k[2:] for k, x in opts.items() if k != "--delete" and str(c["cfg"].get(k[2:])) != x}
        writes = {"cpuset.cpus.effective", *(["cpu.weight"] if "cpuunits" in new else []),
                  *(["memory.swap.max"] if "swap" in new else []),
                  *(["memory.high", "memory.max"] if "memory" in new else [])}
        if st.get("ct_set_partial") and "memory" in new:   # ct_set_partial: n sets that fail at memory.max, after swap's and memory.high
            st["ct_set_partial"] -= 1   # were written; Proxmox then leaves the config as it was
            was, c["cfg"] = c["cfg"], {**c["cfg"], **{k[2:]: x for k, x in opts.items()}}
            cgroup(gp[4], only=writes - {"memory.max", "cpuset.cpus.effective"})
            c["cfg"] = was
            save()
            print("unable to hotplug memory: write failed", file=sys.stderr)
            sys.exit(255)
        if opts.get("--delete") == "cores":   # as Proxmox: every host core
            c["cfg"].pop(opts.pop("--delete"))
        if "--delete" in opts:   # as Proxmox: an unusedN line deleted frees its volume, which must be on the node
            k = opts.pop("--delete")
            vol = c["cfg"].pop(k).split(":", 1)[1]
            if k.startswith("unused"):
                vols = st.setdefault("vols", {}).setdefault(c["node"], [])
                if vol not in vols:
                    print(f"zfs error: cannot open '{DISK_POOL}/{vol}': dataset does not exist", file=sys.stderr)
                    sys.exit(255)
                vols.remove(vol)
                shutil.rmtree(os.path.join(d, "disk-" + vol), ignore_errors=True)
        assert "--rootfs" not in opts or c["status"] == "stopped", "a root filesystem swapped while it runs"
        c["cfg"].update({k[2:]: x for k, x in opts.items()})
        st.setdefault("ct_sets", []).append(opts)
        if c["status"] == "running":
            cgroup(gp[4], only=writes)
        save()
    elif a[0] == "get" and path.endswith(f"/storage/{DISK}/content"):   # a node's datasets of one guest
        v = a[a.index("--vmid") + 1]
        out([{"volid": DISK + ":" + x} for x in st.get("vols", {}).get(gp[2], []) if f"-{v}-disk-" in x]
            + strays(DISK, gp[2], v))
    elif a[0] == "get" and len(gp) == 4 and gp[3] == "storage":   # a node's storages; "storages": more of them
        out([{"storage": DISK, "active": 1}] + [{"active": 1, **x} for x in st.get("storages", [])])
    elif a[0] == "get" and path == "/storage":   # the same ones' configuration
        out([{"storage": DISK, "type": "zfspool", "pool": DISK_POOL}] + st.get("storages", []))
    elif (a[0] == "get" and len(gp) > 5 and gp[5] == "content"
          and gp[4] in [x["storage"] for x in st.get("storages", [])]):
        out(strays(gp[4], gp[2], a[a.index("--vmid") + 1]))
    elif a[0] == "create" and path.endswith(f"/storage/{DISK}/content"):
        opts = dict(zip(a[2::2], a[3::2]))
        assert opts["--format"] == "subvol" and opts["--size"].endswith("G"), opts
        vols = st.setdefault("vols", {}).setdefault(gp[2], [])
        assert opts["--filename"] not in vols, "a dataset that's there already"
        vols.append(opts["--filename"])
        st.setdefault("allocs", []).append([gp[2], opts["--filename"], opts["--size"]])
        print(DISK + ":" + opts["--filename"])
        save()
    elif len(gp) > 4 and gp[3] == "lxc" and a[0] == "create" and path.endswith("/status/start"):
        cts[gp[4]]["status"] = "running"
        cgroup(gp[4])
        save()
    elif len(gp) > 4 and gp[3] == "lxc" and a[0] == "create" and path.endswith("/status/shutdown"):
        cts[gp[4]]["status"] = "stopped"
        save()
    # ---- guests through the API (step 5): config is kept as Proxmox would, disks swap into unusedN
    elif a[0] == "create" and path.endswith("/qemu") and path.count("/") == 3:
        if st.get("import_fail_create"):
            print("import timed out", file=sys.stderr)
            sys.exit(255)
        opts = dict(zip(a[2::2], a[3::2]))
        v = opts["--vmid"]
        importing(v, path.split("/")[2])
        img = opts["--scsi0"].split(f"import-from={IMG}:import/")[1].split(",")[0]
        vms[v] = {"name": opts["--name"], "tags": opts["--tags"], "status": "stopped", "node": path.split("/")[2],
                  "disks": 1, "image": img, "net0": opts["--net0"],
                  "cfg": {"scsi0": f"{DISK}:vm-{v}-disk-0,discard=on,size=3G", "tags": opts["--tags"],
                          "description": opts.get("--description", ""), "onboot": opts["--onboot"],
                          "name": opts["--name"], "memory": opts["--memory"], "cores": int(opts["--cores"]),
                          "net0": opts["--net0"], "ipconfig0": opts["--ipconfig0"],
                          **({"cpuunits": int(opts["--cpuunits"])} if "--cpuunits" in opts else {})}}
        st["created"] = st.get("created", 1700000000) + 1   # as Proxmox: when it was made, never changed by a set
        vms[v]["cfg"]["meta"] = f"creation-qemu=10.1.2,ctime={st['created']}"
        st.setdefault("images_of", {})[f"{DISK}:vm-{v}-disk-0"] = img
        save()
    elif a[0] == "set" and path.endswith("/resize"):
        v = path.split("/")[4]
        c = vms[v]["cfg"]
        c["scsi0"] = c["scsi0"].rsplit("size=", 1)[0] + "size=" + a[a.index("--size") + 1]
        save()
    elif a[0] == "set" and path.endswith("/config"):
        v = path.split("/")[4]
        c = vms[v]["cfg"]
        opts = dict(zip(a[2::2], a[3::2]))
        def unused(vol):
            k = 0
            while f"unused{k}" in c:
                k += 1
            c[f"unused{k}"] = vol
        config_lock(v)
        if "--scsi0" in opts and "import-from=" in opts["--scsi0"] and st.get("import_hang"):
            # import_hang: seconds the import's qemu-img takes, as in Proxmox a child of the process with the lock. Its
            # volume is there from the start; it holds the lock file "importing" for as long as it runs.
            st.setdefault("strays", {}).setdefault(gp[2], []).append(f"{DISK}:vm-{v}-disk-{vms[v]['disks']}")
            save()
            with open(os.path.join(d, f"lock-{v}"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with open(os.path.join(d, "importing"), "w") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    child = subprocess.Popen(["sleep", str(st["import_hang"])], pass_fds=[f.fileno()],
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
                child.wait()
        if "--scsi0" in opts and "import-from=" in opts["--scsi0"] and st.get("import_fail"):
            print("import failed: no space left", file=sys.stderr)
            sys.exit(255)
        if "--scsi0" in opts:
            old = c["scsi0"].split(",")[0]
            if "import-from=" in opts["--scsi0"]:
                new = f"{DISK}:vm-{v}-disk-{vms[v]['disks']}"
                vms[v]["disks"] += 1
                src = opts["--scsi0"].split(f"import-from={IMG}:import/")[1]
                st.setdefault("images_of", {})[new] = src.split(",")[0]
                to = st.get("move_on_swap", {}).pop(v, None)   # HA's failback, stopped, right after the swap
                if to:
                    vms[v]["moved_to"] = to
            else:
                new = opts["--scsi0"].split(",")[0]
                for k2 in [k for k, x in c.items() if k.startswith("unused") and x == new]:
                    del c[k2]
            c["scsi0"] = new + ",discard=on,size=4G"
            unused(old)
        if "--scsi1" in opts:
            c["scsi1"] = f"{DISK}:vm-{v}-disk-{vms[v]['disks']},size=1G"
            vms[v]["disks"] += 1
        for k in filter(None, opts.get("--delete", "").split(",")):
            c.pop(k, None)
        if "--onboot" in opts:
            c["onboot"] = opts["--onboot"]
        if "--description" in opts:
            c["description"] = opts["--description"]
        # what a new guest's create sets
        for k in ("--memory", "--cores", "--cpuunits", "--net0", "--ipconfig0", "--name"):
            if k in opts:
                c[k[2:]] = int(opts[k]) if k == "--cores" else opts[k]
        save()
    elif a[0] == "create" and path.endswith("/move_disk"):   # --disk D --target-vmid T --target-disk D2: reassign
        # As Proxmox's reassign: the same node, the disk not in use (here: both VMs stopped, stricter than Proxmox),
        # the target slot free; the volume renamed to the target's next disk and its config line moved, in one go.
        # move_fail: refuse it; move_lose: move it from the source and attach it nowhere (a broken reassign).
        v = path.split("/")[4]
        opts = dict(zip(a[2::2], a[3::2]))
        t, disk, tdisk = opts["--target-vmid"], opts["--disk"], opts["--target-disk"]
        src, dst = vms[v], vms.get(t)
        if (st.get("move_fail") or dst is None or src["status"] != "stopped" or dst["status"] != "stopped"
                or src.get("moved_to", src.get("node")) != dst.get("moved_to", dst.get("node"))
                or disk not in src["cfg"] or tdisk in dst["cfg"]):
            st.setdefault("moves_refused", []).append(f"{v} {disk} -> {t} {tdisk}")
            save()
            print(f"can't reassign {disk} of VM {v} to VM {t}", file=sys.stderr)
            sys.exit(255)
        line = src["cfg"].pop(disk)
        if not st.get("move_lose"):
            dst["cfg"][tdisk] = f"{DISK}:vm-{t}-disk-{dst['disks']}," + line.split(",", 1)[1]
            dst["disks"] += 1
        st.setdefault("moves", []).append(f"{v} {disk} -> {t} {tdisk}")
        # as Proxmox VE 9.3.1 answers: the task's ID, its worker ID holding a ">"
        upid = f"UPID:{path.split('/')[2]}:00002A0C:00024B7A:6B2BEA97:qmmove:{v}-{disk}>{t}-{tdisk}:root@pam:"
        st.setdefault("tasks_done", []).append(upid)
        save()
        out(upid)
    elif a[0] == "create" and path.endswith("/status/start"):
        config_lock(path.split("/")[4])
        if int(path.split("/")[4]) in st.get("start_fail", []):   # start_fail: [vmid]: its start task fails
            print("volume does not exist", file=sys.stderr)
            sys.exit(255)
        vms[path.split("/")[4]]["status"] = "running"
        to = st.get("move_on_start", {}).pop(path.split("/")[4], None)   # HA's failback, as it starts
        if to:
            vms[path.split("/")[4]]["moved_to"] = to
        save()
    elif a[0] == "create" and path.endswith("/status/shutdown"):
        vms[path.split("/")[4]]["status"] = "stopped"
        save()
    elif path.startswith("/cluster/ha/resources"):
        ha = st.setdefault("ha", {})
        if a[0] == "get":
            out([{"sid": k, "state": v} for k, v in ha.items()])
        elif a[0] == "create":
            ha[a[a.index("--sid") + 1]] = a[a.index("--state") + 1]
        elif a[0] == "set":
            assert path.rsplit("/", 1)[1] in ha, path
            ha[path.rsplit("/", 1)[1]] = a[a.index("--state") + 1]
        elif a[0] == "delete":
            sid = path.rsplit("/", 1)[1]
            opts = dict(zip(a[2::2], a[3::2]))
            if "--purge" in opts and st.get("ha_no_purge"):   # pve-ha-manager before 5.0.7, which leaves rules alone
                print("Unknown option: purge\n400 unable to parse option", file=sys.stderr)
                sys.exit(255)
            ha.pop(sid, None)
            if opts.get("--purge", "1") == "1" and not st.get("ha_no_purge"):   # as Proxmox: an emptied rule goes too
                for name, r in list(st.get("rules", {}).items()):
                    left = [m for m in r["resources"].split(",") if m != sid]
                    if not left:
                        del st["rules"][name]
                    elif left != r["resources"].split(","):
                        r["resources"], r["digest"] = ",".join(left), r["digest"] + "x"
        save()
    elif path == "/cluster/ha/rules" and a[0] == "get":   # each has rule, type, resources, digest
        out(list(st.get("rules", {}).values()))
    elif path.startswith("/cluster/ha/rules/"):   # node-affinity rules, made by hand; only their resources change
        rules = st.setdefault("rules", {})
        r = rules.get(path.rsplit("/", 1)[1])
        if r is None:
            print("no such ha rule", file=sys.stderr)
            sys.exit(2)
        if a[0] == "get":
            out(r)
        elif a[0] == "set":
            opts = dict(zip(a[2::2], a[3::2]))
            assert opts.get("--type") == r["type"] and opts.get("--digest") == r["digest"], opts
            # As Proxmox: a member that isn't in HA is refused. Only this stub's own guests are checked: the others a
            # test names (ct:9012, say) count as in HA.
            out_of_ha = [m for m in opts["--resources"].split(",")
                         if m.split(":")[1] in vms and m not in st.get("ha", {})]
            if out_of_ha:
                print(f"cannot use unmanaged resource(s) {', '.join(out_of_ha)}.", file=sys.stderr)
                sys.exit(255)
            r["resources"], r["digest"] = opts["--resources"], r["digest"] + "x"
        save()
    elif path.startswith("/cluster/replication"):
        jobs = st.setdefault("repl", [])
        if a[0] == "get":
            out([{"id": j["id"], "guest": int(j["id"].split("-")[0]), "target": j["target"],
                  "remove_job": j.get("remove_job")} for j in jobs])
        elif a[0] == "create":
            jobs.append({"id": a[a.index("--id") + 1], "target": a[a.index("--target") + 1]})
        elif a[0] == "delete" and st.get("repl_lazy"):   # as Proxmox: marked, pvesr removes the copies and the job
            j = next(j for j in jobs if j["id"] == path.rsplit("/", 1)[1])
            assert not j.get("remove_job"), "a job deleted twice"
            j["remove_job"] = "full"
        elif a[0] == "delete":
            st["repl"] = [j for j in jobs if j["id"] != path.rsplit("/", 1)[1]]
        save()
    elif a[0] == "create" and "/replication/" in path and path.endswith("/schedule_now"):
        jid = path.split("/")[4]
        st.setdefault("repl_now", []).append([path.split("/")[2], jid])
        if not st.get("repl_stuck"):   # a target offline: the job (and its copies) stay
            st["repl"] = [j for j in st.get("repl", []) if not (j["id"] == jid and j.get("remove_job"))]
        save()
    elif a[0] == "create" and path.endswith("/agent/ping"):
        if st.get("agent_dead"):
            sys.exit(1)
    elif a[0] == "get" and path.endswith("/agent/network-get-interfaces"):
        # "addresses": {vmid: [answer, ...]}: the answers in turn, the last one kept: IPv4 addresses in a list, or
        # null, the agent not answering. Loopback and an IPv6 address are always there, as in a real guest.
        said = st["addresses"][path.split("/")[4]]
        now = said.pop(0) if len(said) > 1 else said[0]
        save()
        if now is None:
            print("QEMU guest agent is not running", file=sys.stderr)
            sys.exit(255)

        def iface(name, *addrs):
            return {"name": name, "ip-addresses": [
                {"ip-address": x, "ip-address-type": "ipv6" if ":" in x else "ipv4", "prefix": 8} for x in addrs]}
        out({"result": [iface("lo", "127.0.0.1", "::1"), iface("ens18", *now, "2001:db8::1"), {"name": "sit0"}]})
    elif a[0] == "create" and path.endswith("/template"):   # qm template: never started from here on
        tf = st.get("template_fail")   # true: every VM; a list: those VMIDs
        if tf is True or (isinstance(tf, list) and path.split("/")[4] in tf):
            print("template failed", file=sys.stderr)
            sys.exit(255)
        vms[path.split("/")[4]]["cfg"]["template"] = 1
        save()
    elif a[0] == "delete" and path.count("/") == 4 and "/qemu/" in path:
        v = path.split("/")[4]
        if vms[v].get("cfg", {}).get("template") and v in st.get("linked", []):   # as Proxmox: nothing changes
            print(f"base volume '{DISK}:base-{v}-disk-0' is still in use by linked cloned", file=sys.stderr)
            sys.exit(255)
        vms.pop(v)
        if "--destroy-unreferenced-disks" in a:   # as Proxmox: every volume named for the VM on its node goes too
            gone = [x["volid"] for x in strays("", gp[2], v)]
            if gone:
                st["strays"][gp[2]] = [x for x in st["strays"][gp[2]] if x not in gone]
        st.setdefault("acl", {}).pop("/vms/" + path.split("/")[4], None)   # like Proxmox, --purge or not
        save()
    elif a[0] == "get" and path.endswith("/snapshot"):
        out([{"name": n} for n in vms[path.split("/")[4]].get("snapshots", [])] + [{"name": "current"}])
    elif a[0] == "create" and path.endswith("/snapshot"):
        v = path.split("/")[4]
        assert vms[v]["status"] == "stopped", "a clean snapshot of a running VM"
        vms[v].setdefault("snapshots", []).append(a[a.index("--snapname") + 1])
        save()
    elif a[0] == "set" and path == "/access/acl":
        st.setdefault("acl", {})[a[a.index("--path") + 1]] = [a[a.index("--users") + 1], a[a.index("--roles") + 1],
                                                            a[a.index("--propagate") + 1]]
        save()
    elif a[0] == "get" and "/tasks/" in path and path.endswith("/status"):   # a move's task, by its whole ID
        if path.split("/")[4] not in st.get("tasks_done", []):
            print("400 Parameter verification failed: upid: value does not look like a valid upid", file=sys.stderr)
            sys.exit(2)
        out({"status": "stopped", "exitstatus": "OK"})
    elif a[0] == "get" and path.endswith("/tasks"):   # running tasks (download_running): "tasks", a list, else none
        out(st.get("tasks", []))
    elif a[0] == "get" and path == "/nodes":
        out([{"node": n, "status": s} for n, s in st.get("nodes", {node: "online"}).items()])
    elif a[0] == "get" and path == "/cluster/status":   # membership: "unknown" (pvestatd silent) is up
        nodes = st.get("nodes", {node: "online"})
        out(([{"type": "cluster", "name": "stub", "nodes": len(nodes), "quorate": 1}] if len(nodes) > 1 else [])
            + [{"type": "node", "name": n, "online": int(s != "offline")} for n, s in nodes.items()])
    elif a[0] == "get" and path.endswith(f"/storage/{IMG}/status"):
        av = st.get("avail", 100 * 2**30)
        out({"avail": av.get(path.split("/")[2], 100 * 2**30) if isinstance(av, dict) else av})
    elif a[0] == "get" and path.endswith(f"/storage/{IMG}/content") and a[a.index("--content") + 1] == "vztmpl":
        n = path.split("/")[2]
        if n == node:
            files = st.get("vztmpl", []) + (sorted(os.listdir(st["vztmpl_dir"])) if st.get("vztmpl_dir") else [])
        else:
            r = os.path.join(d, "nodes", n, "vztmpl")
            files = sorted(os.listdir(r)) if os.path.isdir(r) else []
        out([{"volid": f"{IMG}:vztmpl/" + f} for f in files if not f.endswith(".part")])
    elif a[0] == "get" and path.endswith(f"/storage/{IMG}/content"):
        n = path.split("/")[2]
        if n == node:
            files = st.get("import", []) + sorted(os.listdir(st["import_dir"]))
        else:
            r = os.path.join(d, "nodes", n, "import")
            files = sorted(f for f in os.listdir(r) if not f.endswith(".part")) if os.path.isdir(r) else []
        out([{"volid": f"{IMG}:import/" + f} for f in files if not f.endswith(".part")])
    elif a[0] == "get" and len(gp) == 8 and gp[5] == "snapshot" and gp[7] == "config":   # "snapcfg": {name: config}
        assert gp[6] in vms[gp[4]].get("snapshots", []), "the config of a snapshot that was never taken"
        out(vms[gp[4]].get("snapcfg", {}).get(gp[6], {}))
    elif a[0] == "get" and path.endswith("/config"):
        v = path.split("/")[4]
        x = vms.get(v) or next(({"tags": o.get("tags", ""), "name": o.get("name", ""),
                                 "description": o.get("description", "")}
                                for o in st.get("others", []) if str(o["vmid"]) == v), None)
        if "cfg" in x:
            out(x["cfg"])
            sys.exit(0)
        out({"scsi0": f"{DISK}:vm-{v}-disk-0,discard=on,size={x.get('size', 4)}G", "tags": x.get("tags", ""),
             "name": x.get("name", ""), "description": x.get("description", "")})
    elif a[0] == "get" and len(gp) == 4 and gp[3] == "status":   # memory: {node: MiB available}, else 64 GiB
        free = st.get("memory", {}).get(gp[2], 65536) * 2**20
        out({"memory": {"total": 128 * 2**30, "used": 128 * 2**30 - free, "free": free, "available": free}})
    elif a[0] == "get" and path.endswith(f"/storage/{DISK}/status"):
        out({"type": st.get("disk_type", "zfspool")})
    elif a[0] == "get" and path.endswith("/status/current"):
        out({"status": vms[path.split("/")[4]]["status"]})
    elif "/agent/exec" in path and refuse(path.split("/")[4], "guest-" + path.rsplit("/", 1)[1]):
        pass
    elif a[0] == "create" and path.endswith("/agent/exec") and (
            "--input-data" not in a or "--command" in a and a[a.index("--command") + 1] == "sh"
            and "BAKE_EOF_" not in a[a.index("--input-data") + 1]):
        # wait_agent's probes: `true` (listed in "probes"), and CLOUD_INIT_DONE through sh ("cloud_init_probes"); a
        # script exec() runs through sh (a family's bootstrap: its heredoc's BAKE_EOF_) runs as any other below
        v = path.split("/")[4]
        ci = "--input-data" in a
        st.setdefault("cloud_init_probes" if ci else "probes", []).append(v)
        # "exec_down": {vmid: n}: the agent answers a ping but its next n guest-execs fail, as while it restarts.
        # "cloud_init": {vmid: [answer, ...]}: the next cloud-init probes' answers in turn, "running" (it exits 1:
        # still running at the probe's timeout) or "restart" (the agent restarted under it: gone); then finished.
        down = st.get("exec_down", {})
        said = st.get("cloud_init", {}).get(v, []) if ci else []
        answer = said.pop(0) if said else None
        if down.get(v) or answer == "restart":
            if down.get(v):
                down[v] -= 1
            save()
            print("QEMU guest agent is not running", file=sys.stderr)
            sys.exit(255)
        st.setdefault("execs", []).append({"exited": 1, "exitcode": 1 if answer == "running" else 0, "out-data": "",
                                           "err-data": ""})
        out({"pid": len(st["execs"]) - 1})
        save()
    elif a[0] == "create" and path.endswith("/agent/exec"):
        v = path.split("/")[4]
        script = a[a.index("--input-data") + 1]
        code, outd, hang = run_script(vms[v]["name"], script)
        st.setdefault("execs", []).append({"exited": 0 if hang else 1, "exitcode": None if hang else code,
                                           "out-data": outd, "err-data": st.get("err", "boom\n") if code else ""})
        if any(x in script for x in st.get("lost", [])):
            st["execs"][-1]["lost"] = True
        out({"pid": len(st["execs"]) - 1})
        save()
    elif a[0] == "get" and path.endswith("/agent/exec-status"):
        pid = int(a[a.index("--pid") + 1])
        # "lost": substrings: a script holding one is lost by the agent (killed out of memory with it, and restarted)
        if st["execs"][pid].get("lost"):
            print(f"Agent error: PID {pid} does not exist", file=sys.stderr)
            sys.exit(255)
        out(st["execs"][pid])
    else:
        print("fake pvesh: unexpected " + " ".join(a), file=sys.stderr)
        sys.exit(9)
