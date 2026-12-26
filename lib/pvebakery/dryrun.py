"""pvebakery.dryrun: the dry run: what each pipeline would build and why (plan()).

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""

from pvebakery import config, distribution, integrity, pipeline, times, upstream


def recipe_sources(recipe):
    s = {recipe["parent"]}
    for c in recipe["components"]:
        s |= {v["resolve"] for v in (c.get("parameters") or {}).values() if isinstance(v, dict)}
    return sorted(s)


# ---- the dry run -----------------------------------------------------------------------------------------

def unpublished(tree, rn):
    """Whether recipe <rn>'s pipeline publishes (recipe_keep) but its newest build wasn't: it was made while the
    keep was 0, so no guest can be made until the next build. False where this node's manifests can't be read."""
    try:
        ms = distribution.newest_manifests(tree).get(rn) or []
    except OSError:
        return False
    return bool(ms) and not distribution.is_published(ms[0]) and distribution.recipe_keep(tree, rn) > 0


def plan(tree, state, sources, now, only=(), security=None):
    """[(pipeline, decision, [reasons])]; decision is build, up to date, waiting, failed, backing off or disabled
    (would …). <security> is integrity.pending_security()'s {pipeline: fixes, or None when its index couldn't be read};
    None: no index at all."""
    out = []
    for name, p in sorted(tree["pipelines"].items()):
        if only and name not in only:
            continue
        rn, _, rv = p["recipe"].partition("/")
        recipe = tree["recipes"][rn][rv]
        rec = state.get(name) or {}
        last = rec if "built" in rec else {}
        reasons, missing = [], []
        if not last:
            reasons.append("never built")
        elif last.get("recipe") != p["recipe"]:
            reasons.append(f"recipe {last.get('recipe')} → {p['recipe']}")
        if last and unpublished(tree, rn):
            reasons.append("last build not published (lifecycle.keep was 0)")
        for s in recipe_sources(recipe):
            cur = sources.get(s)
            if not isinstance(cur, dict) or "version" not in cur:
                why = "unverified" if isinstance(cur, dict) and cur.get("unverified") else "unreachable"
                missing.append(f"{s} {why}: {cur.get('error') if isinstance(cur, dict) else 'not resolved'}")
                continue
            was = (last.get("sources") or {}).get(s)
            if last and was != cur["version"] and p["schedule"]["startCondition"] == "dependency-updates-available":
                reasons.append(f"{s} {was} → {cur['version']}")
        fixes = (security or {}).get(name)
        unknown = security is None or (name in security and security[name] is None)
        if last and fixes and p["schedule"]["startCondition"] == "dependency-updates-available":
            shown = ", ".join(f"{pk} {have} → {fx}" for pk, have, fx in fixes[:3])
            reasons.append(f"security fixes: {shown}" + (f" (+{len(fixes) - 3} more)" if len(fixes) > 3 else ""))
        if last.get("built"):
            age = (times.as_utc(now) - times.read_time(last["built"])).days
            if age >= p["schedule"]["maxAgeDays"]:
                reasons.append(f"last build {age} days ago (max {p['schedule']['maxAgeDays']})")
        failed = rec.get("failed")
        present = pipeline.secrets_present(p)
        refs = pipeline.testsecret_refs(p)   # its source entries: never read here, only their refs compared
        if missing:
            decision, reasons = "waiting", missing + reasons
        elif reasons and failed and failed["recipe"] == p["recipe"] and failed["sources"] == current_versions(
                recipe, sources) and (unknown or failed.get("security", {}) == integrity.fix_set(fixes)) \
                and (present is None or failed.get("testSecrets", present) == present) \
                and rec.get("testSecretRefs", refs) == refs \
                and failed.get("baked", pipeline.baked_inputs(tree, rn)) == pipeline.baked_inputs(tree, rn):
            # The same inputs failed before: not again on every run. A new input (a newer security fix too, a
            # testSecrets file added, removed or made readable, a testSecrets source entry's ref changed, added or
            # removed, or a launch template's `baked` check changed), or a run by hand, retries. Without its security
            # index (None) the fixes count as unchanged, and so do the secrets when this caller can't look (None: a
            # dry run without root); a failure recorded before testSecrets were an input (no field) counts as the
            # same secrets, so this change starts no build by itself; likewise one with no refs in the sidecar
            # (recorded before them, or the sidecar unreadable). A source's value is never an input: a fix in the
            # manager alone needs `pvebakery run`.
            decision = "failed"
            reasons = [f"last build failed at {times.shown_time(failed['at'])} ({failed['stage']}) with these inputs; "
                       f"`pvebakery run {name}` retries"] + reasons
        elif reasons and rec.get("backoff") and \
                times.as_utc(now) < times.read_time(rec["backoff"]["at"]) + config.BACKOFF:
            b = rec["backoff"]
            decision = "backing off"
            reasons = [f"setup failed at {times.shown_time(b['at'])} ({b['stage']}); due again from "
                       f"{times.stamp(times.read_time(b['at']) + config.BACKOFF)}, "
                       f"`pvebakery run {name}` retries now"] + reasons
        elif reasons:
            decision = "build"
        else:
            decision, reasons = "up to date", [f"recipe {p['recipe']}, built {times.shown_time(last.get('built'))}"]
        if not p["enabled"]:
            decision = f"disabled (would: {decision})"
        out.append((name, decision, reasons))
    return out


def current_versions(recipe, sources):
    return {s: sources[s]["version"] for s in recipe_sources(recipe)
            if isinstance(sources.get(s), dict) and "version" in sources[s]}


def resolve_all(names):
    got = {}
    for s in names:
        try:
            got[s] = upstream.resolve(s)
        except Exception as e:   # one unreachable source must not hide the others
            got[s] = {"error": f"{type(e).__name__}: {e}"}
            if isinstance(e, upstream.Unverified):   # its checksum file's signature: warned at once (schedule.daily)
                got[s]["unverified"] = True
    return got
