"""pvebakery.pipeline: one pipeline's build: its phases run in a build instance, the
image sealed, exported, tested and published; the state, back-offs and build logs
(run_pipeline(), build()).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import copy
import datetime
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time

from pvebakery import (cleanup, cluster, common, config, distribution, dryrun, guest, instance, integrity, jobs, launch,
                       owner, parentdefs, parents, pve, recovery, recycle, room, schedule, schema, secretsrc,
                       sshkeys, times, upstream, waiting)


def component_entry(tree, c, resolved):
    """A recipe's component in the manifest: name, version, parameters and, if it has files, each one's sha256 as
    packed for the instance (so the manifest says exactly which bytes went in)."""
    entry = {"name": c["name"], "version": str(c["version"]),
             "parameters": instance.component_params(tree, c, resolved)}
    b64 = tree.get("component_files", {}).get((c["name"], str(c["version"])))
    if b64:
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz") as tar:
            entry["files"] = {m.name: hashlib.sha256(tar.extractfile(m).read()).hexdigest()
                              for m in tar.getmembers() if m.isfile()}
    return entry


def upload_files(inst, name, b64, log, step):
    """A component's files into the instance at COMPONENT_DIR/<name>/, replacing what an earlier phase left there.

    The base64 goes in COMPONENT_CHUNK pieces, each appended to a staging file beside the directory by its own call;
    the last call decodes it, checks the archive's sha256, unpacks it into a new directory and
    only then swaps that in. A mismatch, a failed unpack or an interrupted upload leaves COMPONENT_DIR/<name>/ as it
    was (or absent) and the staging removed: never part of an archive."""
    archive = base64.b64decode(b64)
    sha = hashlib.sha256(archive).hexdigest()
    end = "BAKE_FILES_" + sha[:16]   # base64 has no "_": a chunk can't hold it
    d, stage = f"{config.COMPONENT_DIR}/{name}", f"{config.COMPONENT_DIR}/.{name}.upload"
    chunks = [b64[i:i + config.COMPONENT_CHUNK] for i in range(0, len(b64), config.COMPONENT_CHUNK)]
    for i, chunk in enumerate(chunks):
        script = "set -euo pipefail\n"
        if i == 0:
            script += f"rm -rf '{stage}'\nmkdir -p '{stage}'\n"
        script += f"cat >> '{stage}/b64' <<'{end}'\n{chunk}\n{end}\n"
        if i == len(chunks) - 1:
            script += (f"trap \"rm -rf '{stage}'\" EXIT\n"
                       f"base64 -d '{stage}/b64' > '{stage}/files.tar.gz'\n"
                       f"if ! echo '{sha}  {stage}/files.tar.gz' | sha256sum -c --status; then\n"
                       f"  echo '{name} files: sha256 mismatch after {len(chunks)} chunk(s); nothing unpacked' >&2\n"
                       "  exit 3\nfi\n"
                       f"mkdir '{stage}/new'\ntar -xzf '{stage}/files.tar.gz' --no-same-owner -C '{stage}/new'\n"
                       f"rm -rf '{d}'\nmv '{stage}/new' '{d}'\n")
        code, out, err = inst.exec(script, 300 if i == len(chunks) - 1 else 60, step)
        log.step(step, out, err)
        if code != 0:
            with recovery.stop_deferred():   # a stop now waits until the staging is removed
                try:   # best effort: the next upload starts by removing it anyway, and the seal empties /tmp
                    inst.exec(f"rm -rf '{stage}'\n", 60, step)
                except Exception as e:
                    log.line(f"{step}: staging not removed ({type(e).__name__})")
                raise instance.BuildFailed(step.split("-", 1)[0], f"{name} files",
                                  ("timed out" if code is None else f"exit {code}")
                                  + f" at chunk {i + 1} of {len(chunks)}\n" + common.tail(err or out))
    log.line(f"{step}: unpacked in {d} ({len(chunks)} chunk(s), sha256 {sha[:12]})")


# apt's and dpkg's progress lines, left out of a failed step's ❌: never the error, and enough of them push it out of
# the tail. Not apt's `Err:` or `E:` lines, nor dpkg's `dpkg: error …`
APT_PROGRESS = re.compile(r"(Get|Hit|Ign):\d+ |Fetched \d|Reading package lists|Building dependency tree"
                          r"|Reading state information|\(Reading database|Selecting previously unselected package"
                          r"|Preparing to unpack|Unpacking |Setting up |Processing triggers for |Progress: \[")


PROGRESS_KEEP = 2   # step_output: an all-progress stdout's last lines kept beside stderr


def step_output(out, err, n=8):
    """A failed step's output as its ❌ and the recorded failure show it, <n> lines at most: stdout's last lines,
    apt's and dpkg's progress left out, then `--- stderr ---` and stderr's last lines. Both, because apt runs dpkg on
    a pseudo-terminal: dpkg's and a maintainer script's errors go to stdout, and stderr has only apt's `E: Sub-process
    /usr/bin/dpkg returned an error code (1)` and the step's own line. Each stream gets at least half the room when
    the other has more than its half. Only one stream with anything in it: its tail, without the marker. Nothing but
    progress on stdout (a step that timed out mid-install): its last lines unfiltered all the same, whose last
    `Setting up …` names the package that hung; with nothing on stderr its tail, else its last PROGRESS_KEEP lines
    before stderr's (debconf's `delaying package configuration` or an apt `W:` there doesn't hide it)."""
    raw = [ln for ln in (out or "").strip().splitlines() if ln.strip()]
    o = [ln for ln in raw if not APT_PROGRESS.match(ln.lstrip())]
    e = (err or "").strip().splitlines()
    if not o:
        o = raw[-PROGRESS_KEEP:] if e else raw
    if not e or not o:
        return "\n".join((e or o)[-n:])
    room = n - 1   # the marker's line
    so = min(len(o), room // 2)
    se = min(len(e), room - so)
    so = min(len(o), room - se)
    return "\n".join(o[-so:] + ["--- stderr ---"] + e[-se:])


class Log:
    """One directory per run (like AWSTOE's TOE_<date>_<id>): a file per step, and run.log for the summary."""

    def __init__(self, path):
        self.dir = path
        os.makedirs(path, exist_ok=True)

    def line(self, text):
        self.file_line(text)
        print(text, flush=True)

    def file_line(self, text):
        """<text> in run.log only: a notification puts it in the journal."""
        at = times.stamp(times.utc_now(), "%H:%M:%S")
        with open(os.path.join(self.dir, "run.log"), "a", encoding="utf-8") as f:
            f.write(f"{at} {text}\n")

    def journal_line(self, text):
        """<text> in the journal only (the terminal, for a run by hand), not run.log, which more users may read: a
        secret source's stderr."""
        print(text, flush=True)

    def step_file(self, name):
        """The file step <name>'s whole output goes to: stdout, then `--- stderr ---` and stderr, each attempt's."""
        return os.path.join(self.dir, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".log")

    def step(self, name, out, err):
        with open(self.step_file(name), "a", encoding="utf-8") as f:
            f.write(out or "")
            if err:
                f.write("\n--- stderr ---\n" + err)


def run_phase(inst, tree, recipe, phase, resolved, log):
    """One phase of every component, in recipe order. A step that fails (after maxAttempts) stops the build
    unless its onFailure is Continue or Ignore. Raises BuildFailed."""
    for c in recipe["components"]:
        doc = tree["components"][c["name"]][str(c["version"])]
        params = instance.component_params(tree, c, resolved)
        for ph in doc["phases"]:
            if ph["name"] != phase:
                continue
            files = tree.get("component_files", {}).get((c["name"], str(c["version"])))
            if files and ph["steps"]:
                upload_files(inst, c["name"], files, log, f"{phase}-{c['name']}-files")
            for st in ph["steps"]:
                name = f"{phase}-{c['name']}-{st['name']}"
                if st["action"] == "Reboot":
                    time.sleep(int((st.get("inputs") or {}).get("delaySeconds", 0)))
                    inst.reboot()
                    inst.log.line(f"{name}: rebooted")
                    if files:   # /tmp may be a tmpfs: the later steps of this phase still find the files
                        upload_files(inst, c["name"], files, log, f"{phase}-{c['name']}-files")
                    continue
                script = instance.step_script(st["action"], instance.substitute(st["inputs"], params))
                timeout = st.get("timeoutSeconds", 7200)
                timeout = 86400 if timeout == -1 else timeout
                for attempt in range(1, st.get("maxAttempts", 1) + 1):
                    code, out, err = inst.exec(script, timeout, name)
                    log.step(name, out, err)
                    if code == 0 or code is None:
                        break
                    log.line(f"{name}: attempt {attempt} exited {code}")
                if code == 0:
                    log.line(f"{name}: ok")
                    continue
                # A step that ran out of time may still be running inside: retrying or carrying on beside it could
                # bake its later writes into the image, so a timeout always aborts, whatever onFailure says.
                if code is None or st.get("onFailure", "Abort") == "Abort":
                    raise instance.BuildFailed(phase, f"{c['name']} {st['name']}",
                                               ("timed out" if code is None else f"exit {code}")
                                               + f", all its output in {log.step_file(name)}\n"
                                               + step_output(out, err))
                log.line(f"{name}: failed, {st['onFailure']}")


def health_command(lt):
    """A launch template's whole health check, as a launch or refresh runs it: its `baked` part
    (what the image alone makes true, which the build's test stage runs too, baked_checks) and then its `command`
    (what the launch adds: host key, secrets, files, data volume, launch hook, runner); both must pass."""
    hc = lt["healthCheck"]
    parts = [hc[k] for k in ("baked", "command") if hc.get(k)]
    return parts[0] if len(parts) == 1 else " && ".join(f"{{ {p}\n}}" for p in parts)


def baked_templates(tree, rn):
    """The launch templates of recipe <rn> with a `baked` check, in the order baked_checks runs them: those without a
    hostKey, or a warm pool's typed one, first (no host key of a launch written yet), then by name."""
    return sorted((lt for lt in tree["launch-templates"].values()
                   if lt.get("recipe") == rn and (lt.get("healthCheck") or {}).get("baked")),
                  key=lambda lt: (bool(lt.get("hostKey") or pool_type(lt)), lt["name"]))


def pool_type(lt):
    """A warm pool's hostKeyType as a list of one, or none for the default (its workers' first boot makes that)."""
    t = lt.get("hostKeyType", sshkeys.DEFAULT)
    return [] if t == sshkeys.DEFAULT else [t]


def baked_inputs(tree, rn):
    """What the test stage's baked checks of recipe <rn> are, as one short hash: an input of a recorded failure
    (record_failure, plan()), so a fixed `baked` check retries a build that failed on it."""
    def layout(lt):   # true for the one default key, as before there were types: the hash of such a template stays
        types = [t for _, t in sshkeys.host_keys(lt)] or pool_type(lt)
        return bool(types) if types in ([], [sshkeys.DEFAULT]) else types
    rows = [[lt["name"], lt["healthCheck"]["baked"], layout(lt)] for lt in baked_templates(tree, rn)]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]


def baked_checks(tree, rn, inst, log):
    """The test stage's part of the launch templates' health checks: the `baked` check of every launch template of
    recipe <rn>, enabled or not, in the test instance, so a wrong assumption about a baked file (a second HostKey
    line, say) fails the build rather than the swap in the refresh window. A template with a
    hostKey first gets what its launch writes besides the keys (push_identity: host_key_conf, Proxmox's other host
    keys gone), and throwaway keys of its types, made in the test instance: an image whose OpenSSH lacks a type fails
    here. The ones without run before any of that. A warm pool's hostKeyType is tried the same way, before a refresh
    takes a worker out for it."""
    for lt in baked_templates(tree, rn):
        n = lt["name"]
        script = None
        if pool_type(lt):
            types = pool_type(lt)
            script = (f"set -eu\ncd {sshkeys.SSH_DIR}\n{sshkeys.make_script(*types)}"
                      + sshkeys.offered_script(types, only=False))
        elif lt.get("hostKey"):
            types = [t for _, t in sshkeys.host_keys(lt)]
            d, f, conf = guest.host_key_conf(types)
            # Ed25519: Proxmox's own is the type, unless a template before this one removed it. Any other: its P-256
            # ecdsa key has the P-384 one's name
            made = [f"[ -s {sshkeys.KEY_TYPES[t].file} ] || {{ {sshkeys.make_script(t)}}}\n" if t == sshkeys.DEFAULT
                    else sshkeys.make_script(t) for t in types]
            script = (f"set -eu\ncd {sshkeys.SSH_DIR}\nrm -f {' '.join(sshkeys.other_files(types))}\n"
                      f"install -d -m 755 {d}\nprintf %s {shlex.quote(conf)} > {d}/{f}\nchmod 644 {d}/{f}\n"
                      + "".join(made)
                      + (sshkeys.offered_script(types, only=True) if types != [sshkeys.DEFAULT] else ""))
        if script:
            code, out, err = inst.exec(script, 60, f"test-{n}-host-key")
            log.step(f"test-{n}-host-key", out, err)
            if code != 0:
                raise instance.BuildFailed("test", f"{n} host key layout",
                                           ("timed out" if code is None else f"exit {code}")
                                           + "\n" + common.tail(err or out))
        code, out, err = inst.exec(lt["healthCheck"]["baked"], 60, f"test-{n}-baked")
        log.step(f"test-{n}-baked", out, err)
        if code != 0:
            raise instance.BuildFailed("test", f"{n} baked health check", f"`{lt['healthCheck']['baked']}`: "
                              + ("timed out" if code is None else f"exit {code}") + "\n" + step_output(out, err))
        log.line(f"test: launch template {n}'s baked health check passed")


def next_build(rn, prev):
    """The recipe's next build number: one counter per recipe across its versions, never reset and never one already
    used by a manifest or a file in STORAGE's import or vztmpl, so an image name always means one set of bytes
    (reverting a version bump makes a new number, not a second 1.0.0-1)."""
    used = [prev.get("build", 0)]
    mdir = os.path.join(config.LIB, "images", rn)
    for f in os.listdir(mdir) if os.path.isdir(mdir) else []:
        m = re.fullmatch(r"\d+\.\d+\.\d+-([1-9][0-9]*)\.json", f)
        if m:
            used.append(int(m.group(1)))
    for d in (config.IMPORT_DIR, config.VZTMPL_DIR):
        for f in os.listdir(d) if os.path.isdir(d) else []:
            k = distribution.image_key(f)
            if k and k[0] == rn:
                used.append(k[2])
    return max(used) + 1


def build(tree, name, state, now, commit="", publishing=None):
    """Build, test and publish one image of pipeline <name>; updates <state> in place. Returns the manifest.
    A pipeline whose lifecycle.keep is 0 publishes nothing: once tested, the image is deleted, and the manifest (marked
    `published: false`, with no sha512, size or baseline) is the build's record.
    <publishing>: called once the image is tested and here, before anything of it goes into the library, with the
    seconds the build waited for room beside others: it takes the library lock, and raises a BuildFailed to have the
    image dropped instead.
    Raises BuildFailed (the instances are gone and nothing is published, unless its `published` has the manifest: a
    stop during the cleanup after a good build) or another error."""
    p = tree["pipelines"][name]
    rn, _, rv = p["recipe"].partition("/")
    recipe = tree["recipes"][rn][rv]
    infra = tree["infrastructure"][p["infrastructure"]]
    node = runner = pve.here()
    prev = state.get(name) or {}
    n = next_build(rn, prev)
    publish = distribution.recipe_keep(tree, rn) > 0
    image = f"{config.IMAGE_PREFIX}-{rn}-{rv}-{n}"
    # A failed attempt and the next one share a build number until one succeeds; the time (UTC; prune_logs goes by
    # mtime, never by the name) keeps their logs apart.
    log = Log(os.path.join(config.LOGS, name, f"{rv}-{n}-{times.stamp(now, '%Y%m%dT%H%M%S')}"))
    # The tree's commit only when its COMMIT file names one (a tree that isn't a git checkout has none); pvebakery's
    # own release always, so a run from an unpacked release says which it is
    release = common.release()   # read once: the log and the manifest say the same
    log.line(f"pipeline {name}: building {image} (recipe {p['recipe']}, pvebakery {release}"
             + (f", commit {commit})" if commit else ")"))
    started, durations = time.monotonic(), {}
    made_by = owner.owner_token(node, waiting.queue_proc(os.getpid()), time.time())   # on everything it makes

    # Sources, resolved now. Unreachable, or a checksum file whose signature doesn't verify (upstream.Unverified), is
    # transient: not recorded, so the next run tries again (and fetches the pair afresh).
    resolved = {}
    for s in dryrun.recipe_sources(recipe):
        try:
            resolved[s] = upstream.resolve(s)
        except instance.BuildFailed:   # systemd stopping the run (stopped), not the source
            raise
        except Exception as e:
            why = "unverified" if isinstance(e, upstream.Unverified) else "unreachable"
            raise instance.BuildFailed("setup", s, f"source {why}: {type(e).__name__}: {e}") from None
    parent = resolved[recipe["parent"]]
    versions = {s: v["version"] for s, v in resolved.items()}
    # The security fixes waiting now are an input too: a failure records them, so a newer fix retries (plan()); a
    # good build records those its image still lacks (securityTried). Unreadable: daily() alerts (when an enabled
    # pipeline uses that index; a disabled one run by hand only logs it); build anyway.
    feed = integrity.security_name(tree, name)   # its parent's security index: the only one its image is matched to
    index, _ = integrity.try_security_index(feed)
    fixes = integrity.fix_set(integrity.pending_security(tree, {feed: index}, state).get(name))
    baked = baked_inputs(tree, rn)   # the launch templates' baked checks: an input too
    # A pipeline this runner can't build fails once, recorded, before it downloads or checks anything here.
    fit = None
    if infra["node"] not in ("runner", node):
        fit = instance.BuildFailed("setup", "node",
                          f"infrastructure {p['infrastructure']} builds on {infra['node']}, not {node}")
    elif stale := instance.stale_pins(recipe, resolved):
        # A pinned source has a newer release: recorded, so it fails once per release, until the pin and its hash
        # are bumped in a new recipe version.
        s, pin, cur = stale[0]
        fit = instance.BuildFailed("setup", s, f"{s} {cur} is out, recipe {p['recipe']} pins {pin}: bump the pin "
                                   f"and its hash in a new recipe version")
    if fit:
        record_failure(state, name, p, versions, fixes, now, fit, log, baked=baked)
        raise fit
    need = config.MIN_FREE_GIB + 2 * recipe["rootDiskGiB"]
    node = build_node(infra, runner, need, log)
    # The export before it's published: beside IMPORT_DIR on the same dataset (…/store), so publishing is a rename,
    # not a copy, in a directory of this build's own. On another build node its staging is the same path there, and the
    # tested image comes back into this one's before it's published.
    # Staging leftovers of a run killed outright first, so the space they hold counts as free below; other builds'
    # directories stay (cleanup.py). This build's own directory comes with its first file, once there's room for it.
    top = os.path.join(os.path.dirname(config.IMPORT_DIR), "staging")
    staging = os.path.join(top, owner.owner_dir(made_by))
    left = cleanup.Leftovers(made_by, now)
    for where in dict.fromkeys((runner, node)):
        try:
            cleanup.sweep_staging(where, top, left, log)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as e:   # as no room is
            raise instance.BuildFailed("setup", "staging", f"{where}'s staging not emptied: {type(e).__name__}"
                                       + (f": {e}" if isinstance(e, OSError) else "")) from None
    # The VM instances' cloud-init user data (instance.USER_DATA), written to the build node's storage each build
    # (the runner's own included), replaced whole: pvebakery's own, so the site has nothing to install and a file
    # changed by hand is put back before it's used.
    if recipe["kind"] == "vm":
        try:
            d, q = shlex.quote(os.path.dirname(instance.SNIPPET_FILE)), shlex.quote(instance.SNIPPET_FILE)
            new = f"{q}.{owner.owner_dir(made_by)}.new"   # another build may write it now: each its own, then a rename
            old = shlex.quote(f"{os.path.basename(instance.SNIPPET_FILE)}.{owner.RUN_DIR}*.new")   # a cut-off build's
            out = pve.run_on(node, ["bash", "-c", f"install -d -m 755 {d} && "
                                f"find {d} -maxdepth 1 -name {old} -mmin +60 -delete && cat > {new} && "
                                f"chmod 644 {new} && {{ [ ! -e {q} ] || cmp -s {new} {q} || echo replaced; }} && "
                                f"mv -f {new} {q}"], timeout=60, input=instance.USER_DATA)
            if "replaced" in out:   # a site's own file of that name, or one changed by hand: said, then replaced
                log.line(f"setup: {instance.SNIPPET_FILE} on {node} differed from pvebakery's cloud-init user data; "
                         "replaced (naming.snippet names a file pvebakery owns)")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            raise instance.BuildFailed("setup", "snippet", f"cloud-init user data not written on {node}: "
                                       f"{type(e).__name__}") from None

    def settled(e, stage):
        """The BuildFailed to raise for <e>, which ended this build at <stage>: recorded, unless it says not to be, the
        build node went away, or a stop came from this node shutting down."""
        if not isinstance(e, instance.BuildFailed):
            # A qm/pvesh/qemu-img command that failed, a file not written or unexpected JSON
            detail = getattr(e, "stderr", None) or getattr(e, "output", None) or str(e)
            cmd = " ".join(map(str, e.cmd[:3])) if hasattr(e, "cmd") else type(e).__name__
            e = instance.BuildFailed(stage, cmd, common.tail(str(detail)))
        if not e.record:
            return e
        if e.stage == "stopped":   # sent on this node, whichever one builds
            if waiting.queue_shutdown():
                return shutdown_failure(runner, e, log)
        elif node_lost(node, runner):
            return lost_failure(node, e, log)
        record_failure(state, name, p, versions, fixes, now, e, log, baked=baked)
        return e
    # Leftovers of a run killed outright: a VM or container tagged ours in the range whose build is surely over. On the
    # build node and on this one: a build may have run on either. Before the room is looked at, since they hold some of
    # it: beside another build this one would wait for it in vain. A failure here is recorded, as the build's are.
    try:
        for n_ in dict.fromkeys((node, runner)):
            cleanup.sweep_instances(n_, infra, left, log)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError, OSError,
            instance.BuildFailed) as e:
        raise settled(e, "setup") from None
    # The export (staging) and STORAGE's import share the dataset's quota: room for the image twice over, plus the
    # guard the cache keeps, before anything is written. Not recorded, but backed off (BACKOFF): the next run after
    # the back-off tries again, once there may be room.
    # Kept for this build until it ends, so neither another nor a copy counts on it; beside another build it may wait.
    space = {node: 2 * recipe["rootDiskGiB"]}   # on the runner, if it isn't the build node: the image it publishes
    if publish:
        space.setdefault(runner, recipe["rootDiskGiB"])
    freed_on, waited = room.take_room(node, space, infra["memoryMiB"], log, recycle.pins(tree))
    # The parent on the build node: a download that fails (a mirror blip, one still running, a timeout) isn't
    # recorded, but backed off like free space (BACKOFF).
    vm = recipe["kind"] == "vm"
    store, ext, kind = (("import", ".qcow2", instance.Instance) if vm
                        else ("vztmpl", distribution.LXC_EXT, instance.Container))
    # Said before the look below: from here on no refresh's or distribute's lifecycle deletes it
    before = room.ride_out(lambda: jobs.name_parent(parent["file"]))
    room.wait_parent(parent["file"], before, node, store, log)
    try:
        cached = parent["file"] in pve.cached_files(node, store)
    except room.NO_ANSWER as e:   # it passes: the next run looks again
        raise instance.BuildFailed("setup", "storage", f"{config.STORAGE} on {node} can't be read "
                                   f"({type(e).__name__})") from None
    if not cached:
        try:
            # The room the check above made, by its estimate: free space may not show it yet
            parents.cache_parent(recipe["parent"], parent, node, config.DOWNLOAD_TIMEOUT, freed=freed_on.get(node, 0))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError) as e:
            raise instance.BuildFailed("setup", "parent", f"{parent['file']} not cached: {type(e).__name__}: "
                              f"{common.tail(str(getattr(e, 'stderr', None) or e), 3)}") from None
    # The parent as cached must be the one the index names (a VM's: its upstream's checksum file, under the algorithm
    # its descriptor names; a container's: Proxmox's signed index), whoever put the file there: a cached file is reused
    # by name, so it's hashed at every build. A mismatch is deleted and backed off like a failed download, so the next
    # run after the back-off fetches it again. The manifest's parent.sha512 is pvebakery's own sha512 of the checked
    # file, whatever the upstream's algorithm: hashed again here only when that isn't sha512.
    path = os.path.join(config.IMPORT_DIR if vm else config.VZTMPL_DIR, parent["file"])
    algo = parentdefs.BUILTIN[recipe["parent"]].checksum
    try:
        got = parent_digest(node, runner, path, algo)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, IndexError, ValueError) as e:
        raise instance.BuildFailed("setup", "parent", f"{parent['file']} on {node} not readable to check "
                                   f"({type(e).__name__})") from None
    if got != parent.get(algo):
        try:
            if not parentdefs.parent_of_file(parent["file"]):
                raise OSError(f"{parent['file']} isn't a parent's name")   # deletes only what's ours
            gone = ("deleted, so the next run downloads it again" if room.drop_bad_parent(
                parent["file"], node, lambda limit: os.remove(path) if node == runner else
                pve.run_on(node, ["rm", "-f", path], limit)) else "kept: another build uses it")
        except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            gone = f"not deleted ({type(e).__name__}): delete it by hand"
        raise instance.BuildFailed("setup", "parent", f"{parent['file']} on {node}: {algo} {got[:12]}… isn't the "
                                   f"index's {str(parent.get(algo))[:12]}…; {gone}")
    try:
        parent_sha512 = got if algo == "sha512" else parent_digest(node, runner, path, "sha512")
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, IndexError, ValueError) as e:
        raise instance.BuildFailed("setup", "parent", f"{parent['file']} on {node} not readable to hash "
                                   f"({type(e).__name__})") from None
    if jobs.MAX_BUILDS > 1:
        room.parent_checked()
    # The test stage's secrets (testSecrets: a credential a test phase needs), read now so a missing one stops the
    # build before anything is created. Recorded: a missing file doesn't fix itself, so retrying and posting ❌ on
    # every run would be noise. Which secrets were readable is an input of that failure (secrets_present, plan()), so
    # adding the file (or fixing its permissions) starts a build at the next run. They only ever go into the test
    # instance, on its tmpfs, never into the build instance or the image.
    test_secrets = {}
    for sec in testsecret_files(p):
        try:
            with open(os.path.join(guest.SECRETS_DIR, sec), encoding="utf-8") as f:
                test_secrets[sec] = f.read()
        except OSError as e:
            missing = instance.BuildFailed("setup", "test secrets",
                                           f"{sec} not readable in {guest.SECRETS_DIR} ({type(e).__name__}); "
                                           "adding it or making it readable starts a build at the next run")
            record_failure(state, name, p, versions, fixes, now, missing, log, unread=(sec,), baked=baked)
            raise missing from None
    # Then the {source, ref, as} entries, from their secret sources, as a launch template's are (the runner, the memo,
    # the sanitised errors), {guest} being the test instance's name. Neither is a ❌ (build_locked): a temporary
    # failure is a setup back-off and the source's ⚠️ once a day (report_sources, here: this run's sources are done);
    # a permanent one is recorded, its refs an input (the sidecar, plan()), and the pipeline's ⚠️ once a day.
    if testsecret_refs(p):
        try:
            test_secrets.update(secretsrc.read_testsecrets(p, name, f"{config.INSTANCE_PREFIX}-{name}-{n}-test", log))
        except secretsrc.SecretUnavailable as e:
            if not e.temporary:
                record_failure(state, name, p, versions, fixes, now, e, log, baked=baked)
                schedule.daily_warn(name, f"test-secrets:{name}", now,
                                    f":warning: image pipeline {name} not built: {e.detail.split(': ', 1)[1]}. "
                                    f"A changed testSecrets entry retries; a fix in the manager alone needs "
                                    f"`pvebakery run {name}`", log)
            raise
        finally:
            secretsrc.report_sources(log, now)
    out_file = os.path.join(staging, image + ext)
    instances = []
    published = None   # the manifest, once the build is good and in <state>
    stage = "setup"
    try:
        # Everything from here is recorded when it fails, so the next run doesn't start the same inputs again.
        # (Sources, the pipeline's fit, leftovers, free space and the parent download above are handled before.)
        os.makedirs(staging)   # inside this `try`, whose clean-up removes it
        if node != runner:
            try:
                pve.run_on(node, ["mkdir", "-p", staging], timeout=60)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:   # backed off, as above
                unmade = instance.BuildFailed("setup", "staging", f"{staging} not made on {node}: {type(e).__name__}")
                unmade.record = False
                raise unmade from None

        # Build stage: build instance, upgrade, build + validate phases, packages, seal, export.
        stage = "build"
        fam = integrity.family_of(recipe["parent"])   # its parent's package family: the upgrade, seal and the rest
        t = time.monotonic()
        # A family's bootstrap (apk's: bash) first: every step after it runs under bash.
        try:
            b = new_instance(lambda vmid: kind(node, vmid, f"{config.INSTANCE_PREFIX}-{name}-{n}-build", log, made_by),
                             instances, infra, f"{config.STORAGE}:{store}/{parent['file']}", recipe["rootDiskGiB"],
                             bootstrap=fam.bootstrap)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
                OSError) as e:
            if parent_there(node, store, parent["file"]):
                raise
            # Deleted since it was hashed, by hand or by a lifecycle's `rm` that outlived its time limit: no fault of
            # the recipe's, so backed off, and the next run downloads it again
            gone = instance.BuildFailed("setup", "parent", f"{parent['file']} went from {node} while the build "
                                        f"instance was made from it ({type(e).__name__})")
            gone.record = False
            raise gone from None
        code, out, err = b.exec(fam.upgrade, instance.UPGRADE_TIMEOUT)
        log.step("build-upgrade", out, err)
        if code != 0:
            raise instance.BuildFailed("build", fam.upgrade_what, ("timed out" if code is None else f"exit {code}")
                              + "\n" + common.tail(err or out))
        log.line("build-upgrade: ok")
        if vm and fam.kernel_boots:
            # A kernel the upgrade installed beside the parent's: booted, then the parent's removed, so the image holds
            # only the kernel it boots and the CVE scan doesn't count the old one's (instance.KERNEL_BOOTS_DNF, _DEB).
            code, out, err = b.exec(fam.kernel_boots, 120)
            log.step("build-kernel", out, err)
            if code == 10:
                b.reboot()
                log.line("build-restart: ok (into the upgraded kernel)")
            elif code != 0:
                raise instance.BuildFailed("build", "kernel check", ("timed out" if code is None else f"exit {code}")
                                           + "\n" + common.tail(err or out))
        if vm and fam.old_kernels:   # none for apk: its upgrade replaced the kernel (instance.KERNEL_BOOTS_APK)
            code, out, err = b.exec(fam.old_kernels, 900)
            log.step("build-old-kernels", out, err)
            if code != 0:
                raise instance.BuildFailed("build", "old kernels", ("timed out" if code is None else f"exit {code}")
                                           + "\n" + common.tail(err or out))
        if not vm:
            # Proxmox edits some files at every container start (pve-container's pre-start hook: the tty in
            # container-getty@.service), and the upgrade may have just replaced them with the package's own: started
            # once more, so the image holds them as every guest's start will leave them, and the components run on
            # the system as it will boot.
            b.reboot()
            log.line("build-restart: ok (after the upgrade)")
            # Before the components: one that installs ssl-cert (or something needing it) keeps it, and the package
            # list then says so (baseline_skip).
            code, out, err = b.exec(integrity.purge_ssl_cert(), 600)
            log.step("build-ssl-cert", out, err)
            if code != 0:
                raise instance.BuildFailed("build", "ssl-cert", common.tail(err or out))
        run_phase(b, tree, recipe, "build", resolved, log)
        run_phase(b, tree, recipe, "validate", resolved, log)
        code, out, err = b.exec(integrity.no_updates(recipe["parent"], recipe), 600)   # rebuild, not patch
        log.step("build-no-updates", out, err)
        if code != 0:
            raise instance.BuildFailed("build", "no in-place updates", common.tail(err or out))
        code, pkgs, err = b.exec(fam.package_list, 120)
        if code != 0:
            raise instance.BuildFailed("build", "package list", common.tail(err))
        if instance.stdout_cut(b):
            raise instance.BuildFailed("build", "package list", "the guest agent cut it (over its output limit)")
        # packages are final: the baseline will skip config_dir's files
        integrity.check_config_dir_unowned(b, log, family=fam.name)
        # Before the seal empties apt's lists (dnf's cache). Known limit: these are the lists as the build phases left
        # them, not as the upgrade saw them; a component that runs its own `apt-get update` (dnf refreshes expired
        # metadata itself) can let a mirror that caught up in between count a fix the upgrade never saw as tried. A
        # window of minutes.
        seen = fam.seen(b, [x for x in pkgs.split("\n") if x], index, log)
        if not vm:   # after the components and with no restart before the seal: nothing makes the pair again
            code, out, err = b.exec(integrity.strip_snakeoil(), 120)
            log.step("build-snakeoil", out, err)
            if code != 0:
                raise instance.BuildFailed("build", "snakeoil", common.tail(err or out))
        seal = (instance.vm_seal(fam.seal, recipe) if vm   # keepCockpit, keepKdump: masks left out; AGENT_CONFINED
                else fam.seal_lxc.replace("@SEAL_DROPIN@", config.SEAL_DROPIN)
                .replace("@PRESET@", instance.seal_preset()))
        code, out, err = b.exec(seal, 600)
        log.step("build-seal", out, err)
        if code != 0:
            raise instance.BuildFailed("build", "seal", common.tail(err or out))
        skip = integrity.baseline_skip(recipe, vm, pkgs.split("\n"))
        skip_links = integrity.baseline_skip_links(vm, pkgs.split("\n"))
        skip_shm = integrity.baseline_skip_shm(recipe, vm)
        # the sealed image's system files, for audits
        baseline, nfiles = integrity.record_baseline(b, log, skip, skip_links, skip_shm)
        b.shutdown()
        b.export(out_file)
        b.destroy()
        instances.remove(b)
        durations["build"] = round(time.monotonic() - t)
        try:
            size = pve.run_on(node, ["stat", "-c", "%s", out_file]).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):   # for this line alone
            size = "unknown"
        log.line(f"build stage: {image}{ext} exported ({size} bytes{'' if node == runner else ' on ' + node})")

        # Test stage: a fresh instance from the new image, every component's test phase.
        stage = "test"
        t = time.monotonic()
        # A container (image=True): its cron and shadow files back
        tv = new_instance(lambda vmid: kind(node, vmid, f"{config.INSTANCE_PREFIX}-{name}-{n}-test", log, made_by),
                          instances, infra, out_file, recipe["rootDiskGiB"], image=True)
        if recipe.get("keepAutoUpdates"):   # apt's (dnf's) timers live in the image: held here, before any test runs
            code, out, err = tv.exec(fam.test_hold, 1200, "test-hold-apt")
            log.step("test-hold-apt", out, err)
            if code != 0:
                raise instance.BuildFailed("test", fam.hold_what, ("timed out" if code is None else f"exit {code}")
                                           + "\n" + common.tail(err or out))
            log.line("test-hold-apt: ok")
        for sec, content in test_secrets.items():
            tv.write_file(f"{integrity.TEST_SECRETS}/{sec}", content, stage="test")
            log.line(f"test: secret {sec} written to {integrity.TEST_SECRETS}")
        run_phase(tv, tree, recipe, "test", resolved, log)
        baked_checks(tree, rn, tv, log)
        cves = integrity.cve_scan(tv, recipe["parent"], log)
        reset = integrity.measure_reset(tv, log) if vm else None   # the warm pool's reset: VMs only
        tv.destroy()
        instances.remove(tv)
        if jobs.MAX_BUILDS > 1:   # no more instances: another build may have their room while this one publishes
            room.release_room("memory", "vmids")
        durations["test"] = round(time.monotonic() - t)

        # Publish on this node (distribute() copies it to the others and applies the lifecycle).
        stage = "publish"
        if publish and node != runner:
            fetch_image(node, out_file, log)
        digest = common.sha512(out_file) if publish else None
        if publishing:   # from here to the run's end no refresh, distribute or restore-image runs
            try:
                publishing(waited)
            except instance.BuildFailed as e:
                # The image passed its tests, so nothing is wrong with the inputs, a stop while it waits included: not
                # recorded, and no earlier failure of theirs keeps the next run from building it again.
                e.record = False
                for k in ("failed", "backoff"):
                    state.get(name, {}).pop(k, None)
                raise
        final = os.path.join(config.IMPORT_DIR if vm else config.VZTMPL_DIR, image + ext)
        if os.path.exists(final):   # next_build() makes this impossible unless files were moved by hand
            raise instance.BuildFailed("publish", "exists",
                                       f"{final} already exists; published images are never replaced")
        components = [component_entry(tree, c, resolved) for c in recipe["components"]]   # before the move
        manifest = {
            "image": image, "recipe": rn, "version": rv, "build": n, "kind": recipe["kind"], "file": image + ext,
            "created": times.stamp(now),
            "commit": commit, "pvebakery": release, "pipeline": name, "node": node,
            "rootDiskGiB": recipe["rootDiskGiB"],
            "parent": {"source": recipe["parent"], "version": parent["version"], "file": parent["file"],
                       "sha512": parent_sha512},
            "resolved": versions,
            "components": components,
            "packages": sorted(pkgs.split("\n")) if pkgs else [],
            "durations": durations, "logs": log.dir, "cves": cves,
            "baseline": {"file": image + ".files.gz", "files": nfiles, "sha256": hashlib.sha256(baseline).hexdigest(),
                         "paths": list(integrity.BASELINE_PATHS), "skip": list(skip),
                         "format": integrity.baseline_format(skip_shm),
                         "metaSkip": list(integrity.BASELINE_META_SKIP), "skipLinks": list(skip_links),
                         "skipShm": list(skip_shm)},
        }
        if publish:
            manifest.update(sha512=digest, size=os.path.getsize(out_file))
        else:
            manifest["published"] = False
            del manifest["baseline"]   # no guest will run it, so there's nothing to audit
        if reset is not None:
            manifest["reset"] = reset
        if recipe.get("expectsSecrets"):   # for an audit: what the image's software reads from the guest's secrets
            manifest["expectsSecrets"] = list(recipe["expectsSecrets"])
        if recipe.get("agentPermissive") is False:   # its guests' agent is the package's: no guest-exec, confined
            manifest["agentPermissive"] = False
        manifest["packages"] = [x for x in manifest["packages"] if x]
        # A stop from here on waits until the image, its manifest and <state> all say it's published, and then ends the
        # run as one after a good build (e.published below): between them it would leave an image nothing records.
        with recovery.stop_deferred():
            if publish:   # else the clean-up below deletes it, here and on the build node
                os.makedirs(os.path.dirname(final), exist_ok=True)
                shutil.move(out_file, final)
                bdir = os.path.join(config.LIB, "baselines")
                os.makedirs(bdir, exist_ok=True)
                with open(os.path.join(bdir, image + ".files.gz"), "wb") as f:
                    f.write(baseline)
            common.write_json(os.path.join(config.LIB, "images", rn, f"{rv}-{n}.json"), manifest)
            state[name] = {"recipe": p["recipe"], "sources": versions, "built": manifest["created"], "build": n,
                           "image": image,
                           "securityTried": integrity.security_tried(manifest["packages"], index,
                                                                     prev.get("securityTried"), seen, fam.name)}
            published = manifest
        log.line(f"pipeline {name}: {image} built and tested in {round(time.monotonic() - started)} s, "
                 + (f"{config.STORAGE}:{store}/{image}{ext} on {runner}" if publish else
                    "not published (lifecycle.keep 0)")
                 + (f", built on {node}" if node != runner else ""))
        return manifest
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError,
            OSError) as e:
        # A qm/pvesh/qemu-img command that failed, a file not written or unexpected JSON: a failure of this stage
        # like any other (recorded, alerted once), never an error that starts the same build at every run. A
        # TypeError or AttributeError is a bug here, not in the inputs: it propagates (❌), so the fixed code builds.
        raise settled(e, stage) from None
    except instance.BuildFailed as e:
        if published:   # a stop once the image was in <state>: not a failed build
            e.published = published
            raise
        if e.step == "vmid" and left.spared:   # full with what the clean-up left alone: nothing wrong with the recipe
            e.record = False
        raise settled(e, stage) from None
    finally:
        failed = None if published else sys.exc_info()[1]   # what is ending the build
        try:
            with recovery.stop_deferred():   # a stop now waits until the cleanup is done
                # A test instance that was given testSecrets holds them on its tmpfs: never kept, whatever the
                # infrastructure.
                for inst in instances:
                    if infra["terminateOnFailure"] or (test_secrets and inst.name.endswith("-test")):
                        try:
                            inst.destroy()
                        except Exception as e:   # report, keep going: the next run's leftover sweep retries
                            log.line(f"couldn't destroy {'VM' if vm else 'CT'} {inst.vmid}: {type(e).__name__}: {e}")
                if os.path.isdir(staging):
                    shutil.rmtree(staging)
                if node != runner:
                    try:   # else a later build there does it (cleanup.sweep_staging)
                        pve.run_on(node, ["rm", "-rf", staging], timeout=60)
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                        log.line(f"{node}: staging not emptied ({type(e).__name__}); a later build there does it")
        except instance.BuildFailed as e:   # that stop: it ends the run, and says what the build came to
            if failed is None:
                e.published = published
                raise
            if isinstance(failed, instance.BuildFailed):
                stop = recovery.restore_failed(e, failed)
                if isinstance(failed, (instance.Superseded, instance.NoRoom)):   # still not recorded, nor an alert
                    stop = type(failed)(stop.stage, stop.step, stop.detail)
                stop.recorded, stop.record = failed.recorded, failed.record
                raise stop from None
            log.line(f"{e.detail}, after {type(failed).__name__}")   # a bug here: it ends the run, as itself


VMID_TRIES = 3


def new_instance(make, instances, infra, source, disk_gib, **how):
    """<make>(vmid), an Instance or Container, created from <source> (Instance.create's <how>) and in <instances> for
    the build's clean-up. A guest made outside pvebakery can take the VMID between its choice and the create, which then
    says it exists: that guest is left alone and another VMID tried, VMID_TRIES in all. A create that fails
    otherwise may still run on (its SSH connection dropped), so its instance stays in <instances>."""
    for left in reversed(range(VMID_TRIES)):
        inst = make(room.reserve_vmid(infra))
        instances.append(inst)
        try:
            inst.create(source, infra, disk_gib, **how)
            return inst
        except subprocess.CalledProcessError as e:
            if not left or "already exists" not in str(e.stderr or "") or not taken_by_another(inst):
                raise
            instances.remove(inst)
            inst.log.line(f"{inst.name}: VMID {inst.vmid} has just been taken by another guest; trying another")
    raise AssertionError("unreachable")


def taken_by_another(inst):
    """Whether the guest with <inst>'s VMID, on any node, isn't <inst>. False when there's none or it can't be read:
    then the create failed for a reason of its own."""
    try:
        g = next((g for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm")
                  if int(g.get("vmid", 0)) == inst.vmid), None)
        if g is None:
            return False
        cfg = pve.pvesh_json("get", f"/nodes/{g['node']}/{g['type']}/{inst.vmid}/config")
        return owner.owner_in_note(cfg.get("description")) != inst.made_by
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError):
        return False


def parent_there(node, store, file):
    """Whether parent <file> is in STORAGE on <node>, or that can't be told."""
    try:
        return file in pve.cached_files(node, store)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return True


def build_node(infra, runner, need, log):
    """Where this build runs: the infrastructure's preferredNode when it's online in the cluster
    with room for it there beside other builds (<need> GiB in STORAGE, and memory), else this node (the runner). Read
    once: a build doesn't move."""
    want = infra.get("preferredNode")
    if not want or want == runner:
        return runner
    try:
        online, _ = pve.online_nodes()
        why = None if want in online else "offline or not in the cluster"
        if not why:
            why = room.crowded(want, need, infra["memoryMiB"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError) as e:
        why = f"not readable ({type(e).__name__})"
    if why:
        log.line(f"build node: {want} {why}; building on {runner}")
        return runner
    log.line(f"build node: {want} (the infrastructure's preferredNode)")
    return want


def node_lost(node, runner):
    """The build node went away mid-build: another node that's no longer online (or can't be asked)."""
    if node == runner:
        return False
    try:
        return node not in pve.online_nodes()[0]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError):
        return True


def lost_failure(node, e, log):
    """A failure from losing the build node: transient like an unreachable source (not recorded), so the next run
    builds again, here if that node is still down. Its instances stay on it until a build sweeps them there."""
    log.line(f"build node {node} went away at {e.stage} ({e.step}): not recorded, the next run builds again")
    return instance.BuildFailed(e.stage, e.step, f"{e.detail}\n{node}, the build node, went away mid-build: not "
                                "recorded; the next run builds again (here while it's down); its instances are "
                                "destroyed by the next build there")


def shutdown_failure(runner, e, log):
    """A stop because the runner is shutting down (waiting.queue_shutdown: or it can't tell), not the unit's time limit
    or an operator's: nothing is wrong with the inputs, so it isn't recorded, and the next run builds again if it's
    still due. Wrong only when it couldn't tell: then a build past its time limit runs once more."""
    why = f"{runner} is shutting down, or systemd there can't be asked: not recorded as a failure of the build's inputs"
    log.line(f"stopped: {why}")
    return instance.BuildFailed(e.stage, e.step, f"{e.detail}\n{why}")


def parent_digest(node, runner, path, algo):
    """The parent file <path>'s <algo> digest (parentdefs.CHECKSUMS), hashed where it is: here on the runner, else on
    build node <node> with <algo>sum. Raises ValueError on output that isn't one such digest."""
    if algo not in parentdefs.CHECKSUMS:
        raise ValueError(f"{algo} isn't a checksum pvebakery knows")
    got = common.digest(path, algo) if node == runner else pve.run_on(node, [f"{algo}sum", path], 600).split()[0]
    if not re.fullmatch(rf"[0-9a-f]{{{parentdefs.CHECKSUMS[algo]}}}", got):
        raise ValueError(f"{algo}sum printed no {algo}")
    return got


def fetch_image(node, out_file, log):
    """The tested image from the build node's staging into this one's, checked by its sha512 there, then removed
    there. Nothing is published unless the bytes here are the ones that were tested."""
    want = pve.run_on(node, ["sha512sum", out_file], 1800).split()[0]
    part = out_file + ".fetch"
    cat = shlex.join(pve.node_ssh(node, f"root@{node}", shlex.join(["cat", out_file])))
    pve.run(["bash", "-c", f"set -o pipefail; {cat} > {shlex.quote(part)}"], timeout=3600)   # streamed: gigabytes
    got = common.sha512(part)
    if got != want:
        os.remove(part)
        raise instance.BuildFailed("publish", "copy", f"{os.path.basename(out_file)} from {node}: sha512 "
                                   f"{got[:12]}… isn't {want[:12]}…; not published")
    try:
        pve.run_on(node, ["rm", "-f", out_file], 60)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:   # build()'s clean-up tries again
        log.line(f"publish: {os.path.basename(out_file)} not removed from {node}'s staging yet ({type(e).__name__})")
    os.replace(part, out_file)
    log.line(f"publish: {os.path.basename(out_file)} copied from {node}, sha512 checked")


def record_failure(state, name, p, versions, fixes, now, e, log, unread=(), baked=None):
    """The inputs that failed (security: the fixes waiting, {pkg: version}; testSecrets: which of the pipeline's
    secret files build() could read, {name: present}, as secrets_present says, a read that just failed counting as
    absent; its source entries' refs, in the sidecar: testSecretRefs), so the next run doesn't start the same build
    again (plan() says 'failed'). A back-off from an earlier setup failure no longer applies."""
    e.recorded = True
    state.setdefault(name, {}).pop("backoff", None)
    f = {"recipe": p["recipe"], "sources": versions, "security": fixes,
         "at": times.stamp(now), "stage": f"{e.stage} {e.step}"}
    if p.get("testSecrets"):   # its files' presence ({} with none: a file entry added later retries)
        # unread: the secret whose read just failed is absent, whatever a second look says (one added in between
        # would otherwise be recorded present and never start a build)
        seen = secrets_present(p) or {}
        f["testSecrets"] = {sec: seen.get(sec, False) and sec not in unread for sec in testsecret_files(p)}
    # beside backoff.json, never in state.json (save_state); {} with none, so a source entry added later retries
    state[name]["testSecretRefs"] = testsecret_refs(p)
    if baked is not None:   # the launch templates' baked checks it ran, or would have
        f["baked"] = baked
    state.setdefault(name, {})["failed"] = f
    # In run.log alone: build_locked says it in the journal, with the ❌ (or, for a testSecrets source, without)
    log.file_line(f"pipeline {name}: FAILED at {e.stage} ({e.step}): {e.detail}")


def secrets_dir_searchable():
    """False only when SECRETS_DIR, or a directory above it, exists and refuses the caller (stat: PermissionError, or
    no search permission): then nobody can say what's in it. Missing (FileNotFoundError) is searchable: empty."""
    try:
        os.stat(guest.SECRETS_DIR)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return os.access(guest.SECRETS_DIR, os.X_OK)


def testsecret_files(p):
    """The names of pipeline <p>'s testSecrets that are files in SECRETS_DIR (not {source, ref, as}), in order."""
    return [e[1] for e in map(schema.testsecret_entry, p.get("testSecrets") or []) if e and e[0] == "file"]


def testsecret_refs(p):
    """{name in the test instance: {source, ref}} for pipeline <p>'s {source, ref, as} testSecrets: an input of a
    failed build (the sidecar, plan()), as secrets_present is for its files. Names and refs, never values."""
    return {e[3]: {"source": e[1], "ref": e[2]} for e in map(schema.testsecret_entry, p.get("testSecrets") or [])
            if e and e[0] == "source"}


def testsecret_file_sources(p):
    """The `file` secret sources pipeline <p>'s testSecrets name, sorted (its ✅ says they're for testing only)."""
    return sorted({e[1] for e in map(schema.testsecret_entry, p.get("testSecrets") or [])
                   if e and e[0] == "source" and (config.SECRET_SOURCES.get(e[1]) or {}).get("type") == "file"})


def secrets_present(p):
    """{name: present} for the pipeline's testSecrets files (testsecret_files: its source entries are refs, compared
    by plan() through the sidecar): whether build() could read each file in SECRETS_DIR now, by the
    same open() (opened and closed, never read: no content in the state). An input of a failed build (record_failure,
    plan()): a file added, or one whose permissions or I/O are fixed, flips False → True and starts a build. None
    when SECRETS_DIR exists but the caller can't search it (a dry run without root: /etc/pve/priv is root-only):
    then plan() can't tell and counts the secrets as unchanged, as it does the fixes without a security index.
    SECRETS_DIR missing altogether is a real answer, every secret absent."""
    if testsecret_files(p) and not secrets_dir_searchable():
        return None
    out = {}
    for sec in testsecret_files(p):
        try:
            with open(os.path.join(guest.SECRETS_DIR, sec), encoding="utf-8"):
                out[sec] = True
        except OSError:
            out[sec] = False
    return out


def stopped(signum, frame):
    """systemd stopping the run (the unit's TimeoutStartSec, which is the run's overall limit, `systemctl stop`, or the
    node shutting down): raise into whatever runs now, so build()'s cleanup, record_failure() (not for a shutdown:
    shutdown_failure) and the ❌ happen as for any failure. A second signal during that cleanup is ignored; the unit's
    TimeoutStopSec gives it the time. During a put-back, a build's or failed refresh's cleanup or a new guest's
    create it's called once that is done (recovery.stop_deferred)."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise instance.BuildFailed("stopped", f"signal {signum}",
                      "systemd stopped the run (its time limit, systemctl stop, or the node shutting down); instances "
                      "destroyed")


def run_pipeline(tree, name, now, commit="", state_path=None, reload=None):
    """`run <pipeline>`: the lock, the state, Slack and the metrics line around build(). Returns 0 or 1. <reload>:
    reads and checks the tree again, for what follows the build (build_locked); None: <tree> as it is."""
    previous = signal.signal(signal.SIGTERM, stopped)
    try:
        return run_pipeline_locked(tree, name, now, commit, state_path or config.STATE, reload)
    except instance.BuildFailed:   # a stop outside build()'s own handling: between the lock and build(), or after it
        # returned (the state, Slack)
        common.slack(f":x: image pipeline {name}: systemd stopped the run on {pve.here()} outside the build "
              f"steps (before the build, or while recording and posting its result: journalctl -u "
              f"{config.UNIT_PREFIX}@{name}; what failed before the stop: the newest run.log under "
              f"{os.path.join(config.LOGS, name)}); a result it didn't record is built again, "
              f"and an image it published is copied, by the next run", alert=True)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_pipeline_locked(tree, name, now, commit, state_path, reload=None):
    p = tree["pipelines"][name]
    if not p["enabled"]:
        print(f"{config.LOG_PREFIX}: pipeline {name} is disabled", file=sys.stderr)
        if not jobs.repeatable(state_path):   # another tree or state: the cluster's pipeline may be enabled
            return 1
        os.makedirs(config.LIB, exist_ok=True)
        try:   # else each job that frees the lock would start it again, and those behind it wait for it
            waiting.queue_drop(f"build {name}")
        except OSError as e:
            print(f"{config.LOG_PREFIX}: {waiting.queue_path()}: {e}", file=sys.stderr)
        return 1
    os.makedirs(config.LIB, exist_ok=True)
    with jobs.JobLock(p["recipe"].partition("/")[0]) as lock:
        # A build waits up to LOCK_WAIT for a build slot, and for another build of its recipe to end; a refresh waits
        # the same way for whatever holds the library. Only distribute gives way: a build and a refresh each distribute
        # when they're done.
        again = jobs.repeatable(state_path)
        if jobs.take_lock(lock, f"build {name}", f"pipeline {name}", restart=again):
            return 1
        try:
            return build_locked(tree, name, p, now, commit, state_path, lock, reload, again)
        finally:
            jobs.finish_job(lock, f"build {name}" if again else None)


def build_locked(tree, name, p, now, commit, state_path, lock, reload=None, again=False):
    """run_pipeline_locked's body, with the build's locks <lock> and its entry in run.json held. It takes the library
    too once the image is tested (publishing), and keeps it to the end: publishing, recording, copying, pruning and its
    guests' refresh go undisturbed. Refreshes may have run beside the build until then, from a newer tree than the one
    it loaded, so what follows the build goes by the tree read again (<reload>). <again>: its unit can repeat it, so one
    that finds no room beside others is started again when one of them ends (jobs.finish_job)."""
    try:
        state = load_state(state_path)
    except (ValueError, OSError, config.Invalid) as e:   # truncated, not JSON, wrong shape: say so, build nothing
        common.slack(f":x: image pipeline {name} not run: {state_path} unreadable ({type(e).__name__}: {e})",
                     alert=True)
        return 1
    try:
        prune_logs(now)
    except OSError as e:   # housekeeping: the next run tries again
        print(f"{config.LOG_PREFIX}: old run logs not pruned: {type(e).__name__}: {e}", file=sys.stderr)
    t = time.monotonic()
    before = copy.deepcopy(state.get(name) or {})

    def publishing(waited):
        """The library, then a check that nobody built this pipeline meanwhile: a node that was cut off from the cluster
        doesn't stop the new runner's builds, and its own build must not then go over theirs."""
        jobs.take_library(lock, t, waited)
        try:
            cur = load_state(state_path).get(name)
        except (ValueError, OSError, config.Invalid) as e:
            unread = instance.BuildFailed("publish", "state", f"{state_path} unreadable ({type(e).__name__}: {e})")
            unread.record = False
            raise unread from None
        if recorded_part(cur) != recorded_part(before):
            raise instance.Superseded("publish", "state", f"{state_path} has another build's result for {name} since "
                                      "this one started")
    result = {"event": "pipeline", "pipeline": name, "recipe": p["recipe"], "commit": commit,
              "at": times.stamp(now)}
    stop = None
    try:
        try:
            m = build(tree, name, state, now, commit, publishing)
        except instance.BuildFailed as e:
            if e.published is None:
                raise
            m, stop = e.published, e   # stopped after a good build: recorded below, then not copied nor refreshed
    except instance.Superseded as e:
        result.update(result="failed", stage=e.stage, step=e.step, duration=round(time.monotonic() - t))
        metrics(result)
        common.slack(f":warning: image pipeline {name}: this build on {pve.here()} was dropped, nothing published or "
                     f"recorded: {e.detail}", alert=False)
        return 1
    except instance.NoRoom as e:
        result.update(result="failed", stage=e.stage, step=e.step, duration=round(time.monotonic() - t))
        metrics(result)
        again = again and e.stage != "stopped"   # stopped as it cleaned up: an operator's stop takes it out of line
        if again:
            lock.beside = e.beside
        common.slack(f":warning: image pipeline {name} not built on {pve.here()}: {e.detail}. "
                     + ("It's in line, and starts when another build ends or at the next daily run" if again else
                        "Retries at the next run"), alert=False)
        return 1
    except instance.BuildFailed as e:
        if e.recorded:
            retry = "Retries when an input changes"
        elif e.stage == "setup" and e.step in config.BACKOFF_STEPS:
            state.setdefault(name, {})["backoff"] = {"at": times.stamp(now),
                                                     "stage": f"{e.stage} {e.step}"}
            retry = f"Retries from {times.stamp(now + config.BACKOFF, '%H:%M')} ({config.BACKOFF_H} h back-off)"
        elif e.stage == "stopped":   # a build run by hand may not be due
            retry = "Retries at the next run if it's due"
        else:   # a source unreachable, the build node lost: nothing to wait out
            retry = "Retries at the next run"
        try:
            if not record_state(state_path, name, state.get(name) or {}, now, before):
                retry = "Not recorded: another build of it was, meanwhile"
        except (OSError, ValueError, config.Invalid) as x:   # no quorum, say: the ❌ still goes out
            retry = f"Not recorded ({type(x).__name__}: {x}), so it retries at the next run"
        result.update(result="failed", stage=e.stage, step=e.step, duration=round(time.monotonic() - t))
        metrics(result)
        if isinstance(e, secretsrc.SecretUnavailable):   # a testSecrets source: build() posted its ⚠️ a day, no ❌
            print(f"{config.LOG_PREFIX}: {e.detail}. {retry}", file=sys.stderr)
            return 1
        common.slack(f":x: image pipeline {name} failed at {e.stage} ({e.step}) on {pve.here()}: "
              f"nothing published, running guests unchanged. {retry}, or by hand: "
              f"pvebakery run {name}\n```{common.tail(e.detail, 10).replace('```', '')}```", alert=True)
        return 1
    except Exception as e:   # anything else: still say so
        result.update(result="error", error=f"{type(e).__name__}: {e}", duration=round(time.monotonic() - t))
        metrics(result)
        common.slack(f":x: image pipeline {name} errored on {pve.here()}: {type(e).__name__}: {e}",
              alert=True)
        raise
    try:
        record_state(state_path, name, state[name], now)
    except (OSError, ValueError, config.Invalid) as e:
        # /etc/pve/priv read-only without quorum: published, but the next run may build it again
        common.slack(f":x: image pipeline {name}: {m['image']} "
              f"{'published' if distribution.is_published(m) else 'built and tested'} on {pve.here()}, "
              f"{state_file(e)} not recorded "
              f"({type(e).__name__}: {e}); the next run may build it again", alert=True)
    if jobs.MAX_BUILDS > 1:
        room.release_room()
    # Distribute: every online node gets it; the lifecycle prunes old builds. A failure here leaves the image
    # published on this node and is retried by the next `distribute`.
    lines = []
    run_log = Log(m["logs"]) if m.get("logs") else None   # the build's own run.log too

    def dist_log(x):
        lines.append(x)
        failed = ": FAILED: " in x   # in the ❌ below, so in the journal with it
        try:
            if failed and run_log:
                run_log.file_line(x)
            elif run_log:
                run_log.line(x)
                return
        except OSError:   # the log dataset full: the image is published, so never abort the build over its log
            pass
        if not failed:
            print(x, flush=True)
    alone, bad_tree = None, False   # why only this image is copied: nothing pruned, no guest refreshed
    try:
        if stop:
            raise stop
        try:
            tree = reload() if reload else tree
        except (config.Invalid, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            why = str(e).splitlines()[0][:250] if str(e) else type(e).__name__
            alone, bad_tree = f"the tree doesn't pass its checks any more ({why})", True
        alone = alone or jobs.is_runner()
        dist_fails = (distribution.copy_out(m, log=dist_log) if alone else
                      distribution.distribute(tree, log=dist_log))
    except instance.BuildFailed as e:   # systemd stopped the run before or while copying: it's published; say so
        lines.append(f"distribute: stopped: {e.detail}: FAILED: the next run "
                     f"{'copies it' if distribution.is_published(m) else 'does it'}")
        dist_fails = 1
    nodes_line = next((x for x in lines if x.startswith(f"{config.LOG_PREFIX}: {m['image']} on ")), "")
    cves = m.get("cves") or {}
    cve_text = integrity.cve_text(cves)
    rs = m.get("reset") or {}
    reset_text = ("" if "reset" not in m else   # a container image: no reset measured (VMs' warm pool only)
                  f", reset {rs['median']} s (rollback to agent, worst {rs['worst']})" if "median" in rs
                  else ", reset not measured")
    result.update(result="ok", image=m["image"], parent=m["parent"]["version"], resolved=m["resolved"],
                  durations=m["durations"], duration=round(time.monotonic() - t), cves=cves, reset=rs,
                  distribution_failures=dist_fails)
    metrics(result)
    common.slack(f":white_check_mark: image {m['image']} built and tested "
          f"(parent {m['parent']['source']} {m['parent']['version']}, {len(m['packages'])} packages, "
          f"{cve_text}{reset_text}, {round((time.monotonic() - t) / 60)} min, commit {(commit or '?')[:7]}); "
          + ("not published (lifecycle.keep 0)" if not distribution.is_published(m) else
             'on ' + nodes_line.split(' on ', 1)[1] if nodes_line else 'distribution: see the log')
          + (f"; test secrets from file source {', '.join(testsecret_file_sources(p))}: testing only"
             if testsecret_file_sources(p) else ""), alert=False)
    if dist_fails:   # before the refreshes, which can take long
        failed = [x for x in lines if ": FAILED: " in x]
        for x in failed[:-6]:   # the ❌ has the last six
            print(x, flush=True)
        common.slack(f":x: image {m['image']} built but "
              f"{'not copied to every node' if distribution.is_published(m) else 'distribute failed'} "
              f"({dist_fails} failed); the next run retries:\n"
              f"```{common.tail(chr(10).join(failed), 6).replace('```', '')}```", alert=True)
    stopped_early = any(x.startswith("distribute: stopped") for x in lines)
    if alone:   # an alert when the tree is what's wrong: nothing else would say its guests wait
        common.slack(f":warning: image {m['image']} built on {pve.here()}, but {alone}: old images aren't pruned and "
                     f"its guests aren't refreshed; the runner's next refresh does both", alert=bad_tree)
    try:   # guests made from this recipe move to the new image (two slots: no downtime)
        mine = [g for g, lt in tree["launch-templates"].items() if lt["enabled"] and lt["recipe"] == m["recipe"]]
        # (an empty list would mean "every guest" to refresh_all: no guest of this recipe, no refresh)
        # (stopped_early: systemd is stopping the run, so the guests are left for the next refresh)
        if mine and not stopped_early and not alone:
            # The time now, not when the run started: a long build mustn't swap a guest after its window closed.
            launch.refresh_all(tree, times.utc_now(), mine, clock=times.utc_now)
    except instance.BuildFailed:   # stopped mid-refresh: refresh_all has said so; the image is published either way
        pass
    return 0


LOG_DAYS = 90
LOCK_WAIT = 1800   # seconds a build or a refresh waits for the lock; then it exits, its place kept (waiting.py)


def prune_logs(now):
    """Run directories older than LOG_DAYS go; metrics.jsonl stays."""
    cutoff = (now - datetime.timedelta(days=LOG_DAYS)).timestamp()
    for pipeline in os.listdir(config.LOGS) if os.path.isdir(config.LOGS) else []:
        pdir = os.path.join(config.LOGS, pipeline)
        if not os.path.isdir(pdir):
            continue
        for run_dir in os.listdir(pdir):
            path = os.path.join(pdir, run_dir)
            try:
                old = os.path.isdir(path) and os.path.getmtime(path) < cutoff
            except FileNotFoundError:   # another build prunes them too
                continue
            if old:
                shutil.rmtree(path, ignore_errors=True)


def metrics(record):
    os.makedirs(config.LOGS, exist_ok=True)
    # One write, appended by the kernel: a build and a refresh may each add a line at the same time
    fd = os.open(os.path.join(config.LOGS, "metrics.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)


def backoff_path(state_path):
    """Setup failures' back-offs ({pipeline: {at, stage}}, BACKOFF) beside state.json, not in it: a revert to code
    that doesn't know them then just ignores the file, where an unknown key in state.json would stop every run."""
    return os.path.join(os.path.dirname(state_path), "backoff.json")


def refs_sidecar_path(state_path):
    """A failed build's testSecrets refs ({pipeline: testsecret_refs}, plan()'s input) beside state.json, not in its
    failure record, for the same reason as backoff_path: check_state's strict keys would stop an older pvebakery
    reading the state after a rollback."""
    return os.path.join(os.path.dirname(state_path), "testsecret-refs.json")


def load_state(path):
    """state.json, checked, with each pipeline's back-off (if any) added as rec["backoff"] and a failed build's
    testSecrets refs as rec["testSecretRefs"] (load_refs_sidecar). An unreadable or malformed backoff.json is ignored
    with a line on stderr: that fails open (builds go ahead as if nothing were backed off)."""
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    else:
        schema.check_state(state, path)
    load_refs_sidecar(path, state)
    bp = backoff_path(path)
    try:
        with open(bp, encoding="utf-8") as f:
            backoffs = json.load(f)
        for name, b in backoffs.items():
            schema.keys(b, f"{bp}: {name}", ("at", "stage"), ())
            schema.want(isinstance(b["stage"], str), f"{bp}: {name}", "stage a string")
            schema.check_time(b["at"], f"{bp}: {name}", "at")
    except FileNotFoundError:
        return state
    except (OSError, ValueError, AttributeError, config.Invalid) as e:
        print(f"{config.LOG_PREFIX}: {bp} ignored ({type(e).__name__}: {e})", file=sys.stderr)
        return state
    for name, b in backoffs.items():
        state.setdefault(name, {})["backoff"] = b
    return state


def load_refs_sidecar(path, state):
    """The sidecar's refs added to <state> as rec["testSecretRefs"] for each pipeline whose failure is recorded. An
    unreadable or malformed sidecar is ignored with a line on stderr: plan() then counts the refs as unchanged, as for
    a failure recorded before they were an input."""
    sp = refs_sidecar_path(path)
    try:
        with open(sp, encoding="utf-8") as f:
            refs = json.load(f)
        schema.want(isinstance(refs, dict), sp, "a mapping")
        for name, r in refs.items():
            schema.want(isinstance(r, dict) and all(isinstance(v, dict) and set(v) == {"source", "ref"}
                                                    and all(isinstance(x, str) for x in v.values())
                                                    for v in r.values()), f"{sp}: {name}", "{name: {source, ref}}")
    except FileNotFoundError:
        return
    except (OSError, ValueError, config.Invalid) as e:
        print(f"{config.LOG_PREFIX}: {sp} ignored ({type(e).__name__}: {e})", file=sys.stderr)
        return
    for name, r in refs.items():
        if (state.get(name) or {}).get("failed"):
            state[name]["testSecretRefs"] = r


def recorded_part(rec):
    """Of a pipeline's record, what state.json holds: a build's result. Not its back-off, which lapses by itself, or
    the refs beside it."""
    return {k: v for k, v in (rec or {}).items() if k not in ("backoff", "testSecretRefs")}


def record_state(path, name, rec, now, before=None):
    """Pipeline <name>'s record, <rec>, into the state files, read again under the cluster's mutex: another pipeline's
    build may have written its own since this run read them. <before>: the record this run started from; if the file has
    another by now, nothing is written and it returns False, else True. Raises OSError (its filename says which file)
    or what load_state does."""
    with cluster.mutex() as section:
        state = load_state(path)
        if before is not None and recorded_part(state.get(name)) != recorded_part(before):
            return False
        state[name] = rec
        save_state(path, state, now, section.check)
        return True


def state_file(e):
    """The state file that OSError <e> names, for a message; "state" when it names none of them."""
    f = os.path.basename(str(getattr(e, "filename", None) or "")).removesuffix(".new")
    return f if f.endswith(".json") else "state"


def save_state(path, state, now, check=lambda: None):
    """state.json, then backoff.json, then the refs sidecar, each from its part of <state> (load_state's shape);
    back-offs over by <now> are dropped, so the file doesn't keep them, and refs whose failure a good build cleared.
    The sidecar appears with a pipeline's first recorded failure even with no source entries (record_failure records
    `testSecretRefs` as {}), on purpose: a source entry added later then differs and retries. <check>: called before
    each write (cluster.Section). Raises OSError (its filename says which file)."""
    backoffs = {n: rec["backoff"] for n, rec in state.items() if rec.get("backoff")
                and times.as_utc(now) < times.read_time(rec["backoff"]["at"]) + config.BACKOFF}
    side = ("backoff", "testSecretRefs")
    check()
    common.write_json(path, {n: {k: v for k, v in rec.items() if k not in side} for n, rec in state.items()
                      if set(rec) - set(side)})
    check()
    common.write_json(backoff_path(path), backoffs)
    refs = {n: rec["testSecretRefs"] for n, rec in state.items() if rec.get("failed") and "testSecretRefs" in rec}
    if refs or os.path.exists(refs_sidecar_path(path)):
        check()
        common.write_json(refs_sidecar_path(path), refs)
