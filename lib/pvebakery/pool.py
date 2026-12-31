"""pvebakery.pool: a warm pool's refresh (one worker at a time, through its dispatcher).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import json
import subprocess
import time

from pvebakery import common, config, guest, instance, launch, pipeline, pve, recovery, sshkeys, times

POOL_RELEASE_TIMEOUT = 3600   # the longest job a worker runs, and its reset, before it may be replaced
POOL_POLL = 10
ADDRESS_WAIT = 120   # seconds from a worker's guest agent answering until it must have its row's address


def worker_lt(lt, row):
    """A warm-pool row as a one-guest launch template, so Guest drives it like any other (tags lt-<pool>)."""
    return dict(lt, node=row["node"], vmids=[row["vmid"]], network=dict(lt["network"], mac=row["mac"]))


def pool_dispatcher(tree, lt, state, log):
    """The pool's dispatcher: its template's active slot, where it runs now, running. None if there's none yet."""
    dlt = tree["launch-templates"][lt["dispatcher"]]
    active = (state.get(lt["dispatcher"]) or {}).get("active")
    where = launch.guest_node(active) if active else None
    if not where:
        return None
    d = guest.Guest(dlt, active, log)
    d.node = where
    return d if d.ours() and d.status() == "running" else None


def read_guest(g, path, what):
    code, out, err = g.exec(f"cat '{path}'", 60, what)
    if code != 0:
        raise instance.BuildFailed("refresh", what, f"{g.name}: can't read {path} (exit {code}): {common.tail(err)}")
    if instance.stdout_cut(g):
        raise instance.BuildFailed("refresh", what, f"{g.name}: {path}: cut by the guest agent")
    return out


def guest_now(g):
    """The guest's clock (seconds, with nanoseconds), to compare with the mtime of a file it writes."""
    code, out, _ = g.exec("date +%s.%N", 60, "pool clock")
    try:
        return float(out.strip()) if code == 0 else None
    except ValueError:
        return None


def write_pool(d, lt, rows, have, log):
    """The dispatcher's worker list: the rows that are ready for it, with their host keys. Written only when it
    differs (the dispatcher re-reads it every tick). Returns the guest's time just after it was written (or the
    time now, if it was already right), for wait_released."""
    doc = {"workers": [{"vmid": r["vmid"], "address": r["address"], "hostKey": have[str(r["vmid"])]["hostKey"]}
                       for r in rows]}
    text = json.dumps(doc, indent=1, sort_keys=True) + "\n"
    code, out, _ = d.exec(f"cat '{lt['pool']['file']}' 2>/dev/null", 60, "pool file")
    if not (code == 0 and out == text):
        d.write_file(lt["pool"]["file"], text, public=True)
        log.line(f"{d.name}: {lt['pool']['file']}: {' '.join(str(r['vmid']) for r in rows) or 'no workers'}")
    return guest_now(d)


def wait_released(d, lt, vmid, since, log):
    """Until the dispatcher has let worker <vmid> go: its pool state file (rewritten on every tick, after it re-reads
    the pool file) is newer than `since` (the guest's time when the pool file without <vmid> was written) and doesn't
    list it. So a tick has seen the new pool file, and any job or reset in flight there has finished (the
    dispatcher keeps a busy or resetting worker until it's done). Fails closed: a state file that's missing,
    unreadable or not newer (a dispatcher without it, one too old to write it, or one that isn't ticking) counts as
    still held, and after POOL_RELEASE_TIMEOUT the refresh fails, the worker left as it is."""
    end = time.monotonic() + POOL_RELEASE_TIMEOUT
    path = lt["pool"]["state"]
    while True:
        code, out, _ = d.exec(f"stat -c %.9Y '{path}' && cat '{path}'", 60, "pool state")
        mtime, _, body = out.partition("\n")
        try:
            held = json.loads(body).get("workers", {}) if code == 0 else None
            fresh = since is not None and float(mtime) > since
        except (ValueError, AttributeError):
            held, fresh = None, False
        if fresh and isinstance(held, dict) and str(vmid) not in held:
            return
        if time.monotonic() > end:
            raise instance.BuildFailed("refresh", "pool", f"worker {vmid} not let go by {d.name} after {POOL_RELEASE_TIMEOUT} s "
                              f"({'still held' if fresh else f'no fresh {path}'}); left as it is")
        time.sleep(POOL_POLL)


def guest_ipv4(g):
    """The IPv4 addresses the guest agent reports, loopback left out; None if it can't say now (restarting, frozen)."""
    try:
        ifaces = pve.pvesh_json("get", f"/nodes/{g.node}/qemu/{g.vmid}/agent/network-get-interfaces",
                                timeout=30)["result"]
        found = {a["ip-address"] for i in ifaces for a in i.get("ip-addresses") or ()
                 if a.get("ip-address-type") == "ipv4"}
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError):
        return None
    return sorted(a for a in found if not a.startswith("127."))


def check_address(g, row):
    """The worker has its row's address, the one the dispatcher dials: DHCP gives it only through a reservation of the
    row's MAC, which the site makes. Without one the worker would come up on another address and join the pool, never
    reached. Waits up to ADDRESS_WAIT: the agent can answer before the lease is in."""
    end = time.monotonic() + ADDRESS_WAIT
    seen = None
    while True:
        now = guest_ipv4(g)
        if now is not None:
            seen = now
            if row["address"] in now:
                return
        if time.monotonic() > end:
            has = "its addresses couldn't be read" if seen is None else f"it has {', '.join(seen) or 'no IPv4 address'}"
            raise instance.BuildFailed(
                "refresh", "address",
                f"{g.name}: not on its row's address {row['address']} after {ADDRESS_WAIT} s: {has}. "
                f"Check the DHCP reservation of {row['mac']} to {row['address']}")
        time.sleep(instance.EXEC_POLL)


def worker_host_key(g, t):
    """The worker's host key of type <t>, as `<algorithm> <base64>`. The default type's was made at its first boot. Any
    other is made now, in place of a key under the same name (that boot's ecdsa key is a P-256 one): sshd loads it at
    the start after this one, and this fails if the guest's OpenSSH can't. The worker's other host keys stay: only
    this one is in the dispatcher's list."""
    file = f"{sshkeys.SSH_DIR}/{sshkeys.KEY_TYPES[t].file}"
    if t != sshkeys.DEFAULT:
        script = (f"set -eu\ncd {sshkeys.SSH_DIR}\n{sshkeys.make_script(t)}"
                  f"if command -v restorecon >/dev/null 2>&1; then restorecon {file} {file}.pub; fi\n"
                  + sshkeys.offered_script((t,), only=False))
        code, _, err = g.exec(script, 60, "host key")
        if code != 0:
            raise instance.BuildFailed("refresh", "host key", f"{g.name}: no {t} host key{sshkeys.needs(t)}: "
                                       + ("timed out" if code is None else common.tail(err)))
    return launch.public_key(read_guest(g, file + ".pub", "host key"), f"{g.name}'s host key", (t,))


def setup_worker(tree, lt, row, image, d, key_line, log):
    """One worker from the image: created (not started at boot: the dispatcher's reset starts it), started, its
    address checked against its row, its files and the dispatcher's key in, its health checked, its host key read (and
    made, for a hostKeyType that isn't the default: worker_host_key), shut down cleanly,
    snapshot `clean`, started again, and its ACL entry put back (Proxmox drops a VM's ACL entries when it's destroyed,
    with or without --purge). Returns its host key. A half-made worker is removed."""
    g = guest.Guest(worker_lt(lt, row), row["vmid"], log)
    try:
        g.create_from(image, launch.recipe_disk(tree, image, lt), onboot=False)
        g.start()
        check_address(g, row)   # first: a health check that needs the network would fail without saying why
        g.push_files()
        g.write_file(lt["authorizedKey"]["to"], key_line, public=True)
        g.launch_command()
        if not g.healthy():
            raise instance.BuildFailed("refresh", "health check", f"{g.name}: `{pipeline.health_command(lt)}` didn't pass "
                              f"in {guest.HEALTH_TRIES} tries")
        host_key = worker_host_key(g, lt.get("hostKeyType", sshkeys.DEFAULT))
        g.stop(force=False)   # `clean` must be a quiet disk: a shutdown that has to be forced fails the worker
        pve.api_task(g.node, "create", f"/nodes/{g.node}/qemu/{g.vmid}/snapshot", "--snapname", "clean",
                 "--description", f"{config.LOG_PREFIX}: {image}, quiet disk after a clean shutdown")
        g.start()
        pve.pvesh("set", "/access/acl", "--path", f"/vms/{g.vmid}", "--users", lt["acl"]["user"],
              "--roles", lt["acl"]["role"], "--propagate", "0")
    except Exception:
        with recovery.stop_deferred():   # a stop now waits until the cleanup is done
            try:
                if g.exists():
                    g.discard()
            except Exception as e:
                log.line(f"couldn't destroy VM {g.vmid}: {type(e).__name__}: {e}")
            raise
    log.line(f"{g.name}: ready from {image}, snapshot clean")
    return host_key


def refresh_pool(tree, name, now, log):
    """A warm pool onto its target image and its dispatcher's current key, one worker at a time. A worker is replaced
    when its image, its dispatcher slot, that slot's key or the pool's hostKeyType changed, or it's missing: first left
    out of the dispatcher's pool file, then waited for until the dispatcher lets it go, then destroyed and made again.
    A row that's gone is let go and destroyed the same way. A row whose node changed is made again on its new node the
    same way. A worker whose node is offline, or whose row names an offline node, is left as it is until that node is
    back, so one node down doesn't hold up the others. A failure stops there: the workers not reached yet stay as they
    were and stay in the pool file while they're usable (out of date by image or host key type only). While this node's
    manifests are behind for the recipe the pool's own image is the target (launch.target_image), and a worker out of
    date by those only
    is left; one made again for another reason needs that image's manifest here (launch.check_image, before any
    worker is taken out)."""
    lt = tree["launch-templates"][name]
    state = common.load_json(guest.guests_path())
    cur = state.get(name) or {}
    image = launch.target_image(tree, lt)
    if not image:
        return None
    kt = lt.get("hostKeyType", sshkeys.DEFAULT)
    try:
        d = pool_dispatcher(tree, lt, state, log)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as e:
        # The cluster can't say where the dispatcher runs: quiet while the pool is up to date as far as it can tell
        # (as for an up-to-date guest): the same rows, each on its node and image and following
        # the dispatcher's active slot (its key can't be read; it changes with the slot). Else the ❌: one is due.
        ws = cur.get("workers") or {}
        slot = (state.get(lt["dispatcher"]) or {}).get("active")

        def done(r):
            w = ws.get(str(r["vmid"]))
            want_ = (w.get("want") if isinstance(w, dict) else None) or {}
            return (w.get("node") == r["node"] and want_.get("image") == image and want_.get("dispatcher") == slot
                    and want_.get("hostKeyType", sshkeys.DEFAULT) == kt
                    if isinstance(w, dict) else False)
        if set(ws) == {str(r["vmid"]) for r in lt["workers"]} and all(done(r) for r in lt["workers"]):
            log.line(f"{name}: up to date; where {lt['dispatcher']} runs not read ({type(e).__name__}), so the "
                     "pool not checked; the next apply tries")
            return None
        raise
    if not d:
        raise instance.BuildFailed("refresh", "dispatcher", f"no running {lt['dispatcher']} slot yet; the pool waits for it")
    key = launch.public_key(read_guest(d, lt["authorizedKey"]["from"], "dispatcher key"), f"{d.name}'s worker key",
                            (lt["authorizedKey"].get("type", sshkeys.DEFAULT),))
    key_line = f'restrict,from="{",".join(lt["authorizedKey"]["fromAddresses"])}" {key} {d.name}\n'
    # The default type isn't recorded: workers made before there was a choice are still what's wanted
    want = {"image": image, "dispatcher": d.vmid, "key": key, **({"hostKeyType": kt} if kt != sshkeys.DEFAULT else {})}
    have = dict(cur.get("workers") or {})
    rows = sorted(lt["workers"], key=lambda r: r["vmid"])
    by_id = {str(r["vmid"]): r for r in rows}

    def good():
        return [r for r in rows if (have.get(str(r["vmid"])) or {}).get("want") == want
                and have[str(r["vmid"])].get("node") == r["node"]]

    def usable(leave_out=()):
        """The workers the dispatcher may use now: the good ones, and those out of date by image or host key type
        only (same dispatcher slot and key: they still work), so a change of either takes them out one at a
        time, not all at once."""
        out = []
        for r in rows:
            v = str(r["vmid"])
            w = (have.get(v) or {}).get("want") or {}
            if v not in leave_out and w.get("dispatcher") == want["dispatcher"] and w.get("key") == want["key"]:
                out.append(r)
        return out

    def save():
        state[name] = {"image": image, "dispatcher": d.vmid, "workers": have, "at": times.stamp(now)}
        common.write_json(guest.guests_path(), state)

    found = {str(g.get("vmid")): g for g in pve.pvesh_json("get", "/cluster/resources", "--type", "vm")}
    down = set(pve.online_nodes()[1])
    # Can't be checked, destroyed or made now: on an offline node ("unknown", or that node down), or its row names one.
    # Left as it is.
    away = {v for v in set(have) | set(by_id)
            if (found.get(v) or {}).get("status") == "unknown" or (found.get(v) or {}).get("node") in down
            or (by_id.get(v) or {}).get("node") in down}
    for v in list(have):   # a worker the state calls ready but that's gone, or lost `clean` (by hand): made again
        if v in by_id and v not in away:
            if v not in found or "clean" not in {x.get("name") for x in pve.pvesh_json(
                    "get", f"/nodes/{found[v]['node']}/qemu/{v}/snapshot")}:
                have[v] = dict(have[v], want=None)
    stale = [r for r in rows if r not in good() and str(r["vmid"]) not in away]
    if launch.behind_line(lt):   # this node's manifests are behind: one whose key still works waits for them
        works = usable()
        stale = [r for r in stale if r not in works or have[str(r["vmid"])].get("node") != r["node"]]
    waiting = [str(r["vmid"]) for r in rows if r not in good() and str(r["vmid"]) in away]
    gone = [v for v in have if v not in by_id and v not in away]
    since = write_pool(d, lt, usable(), have, log)
    if waiting:
        log.line(f"{name}: workers {' '.join(waiting)} left as they are until their node is back")
    if not stale and not gone:
        return None
    t0 = time.monotonic()
    for v in gone:
        wait_released(d, lt, v, since, log)
        g = guest.Guest(dict(lt, node=have[v].get("node") or rows[0]["node"], vmids=[int(v)]), int(v), log)
        if v in found:
            g.node = found[v]["node"]
            g.destroy()
        del have[v]
        save()
    if any(image not in pve.cached_files(n, "import") for n in sorted({r["node"] for r in stale})):
        raise instance.BuildFailed("refresh", "image", f"{image} isn't in {config.STORAGE}:import on every worker's node yet")
    for n in sorted({r["node"] for r in stale}):   # before a stale worker is replaced: a refused image costs none
        launch.check_image(n, image)
    for r in stale:
        v = str(r["vmid"])
        g = guest.Guest(worker_lt(lt, r), r["vmid"], log)
        if v in found:
            g.node = found[v]["node"]   # where it is now; it's made again on its row's node
            if not g.ours():
                raise instance.BuildFailed("refresh", "tags", f"VM {v} isn't tagged {g.tags()}; not touching it")
            g.only_its_own()   # before it's taken out of the pool: a refusal leaves it working
            since = write_pool(d, lt, usable(leave_out={v}), have, log)   # this one out; the others keep working
            wait_released(d, lt, v, since, log)
            g.destroy()
        have.pop(v, None)
        save()
        host_key = setup_worker(tree, lt, r, image, d, key_line, log)
        have[v] = {"want": want, "hostKey": host_key, "node": r["node"]}
        save()
        write_pool(d, lt, usable(), have, log)
    summary = (f"{name}: workers {' '.join(str(r['vmid']) for r in stale)} made from {image} for {d.name}"
               + (f", {' '.join(gone)} removed" if gone else "") + f", {len(good())} in its pool"
               + (f", {' '.join(waiting)} waiting for their node" if waiting else ""))
    log.line(f"{name}: refresh took {round(time.monotonic() - t0)} s")   # the summary itself is the ✅ (refresh_one)
    return summary
