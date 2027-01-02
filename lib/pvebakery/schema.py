"""pvebakery.schema: the declarative tree (components, recipes, infrastructure, distribution, pipelines,
launch templates) loaded and checked: check_all(), and the layout check.

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import base64
import contextlib
import datetime
import gzip
import io
import json
import os
import re
import tarfile

import yaml

from pvebakery import config, distribution, guest, parentdefs, resize, sshkeys, times


# ---- loading and checking --------------------------------------------------------------------------------

class Problems(config.Invalid):
    """Every problem check_all found, one line each (str(): the lines, joined)."""

    def __init__(self, lines):
        super().__init__("\n".join(lines))
        self.lines = lines


class _Found:
    """What check_all has found so far: its problem lines in order (each once), the documents that failed (by their
    where, such as recipes/app/1.0.0.yml) and the removed keys already named, so keys() doesn't name them again."""

    def __init__(self):
        self.lines, self.failed, self.removed = [], set(), set()
        self.maybe_built, self.any_built = set(), False

    def add(self, line):
        if line not in self.lines:
            self.lines.append(line)

    @contextlib.contextmanager
    def document(self, where):
        """Checks one document: its first problem other than an unknown or removed key (which keys() and removed()
        add and carry on past) ends it and is added, and the document counts as failed."""
        try:
            yield
        except _Skip:
            self.failed.add(where)
        except config.Invalid as e:
            self.add(str(e))
            self.failed.add(where)
        except OSError as e:   # a directory it can't list (read() and component_files name a file themselves)
            self.add(str(unreadable(where, e)))
            self.failed.add(where)
        except (TypeError, KeyError, AttributeError, ValueError) as e:   # a wrong shape the checks didn't name
            self.add(f"{where}: malformed file: {type(e).__name__}: {e}")
            self.failed.add(where)


def unreadable(where, e):
    """The Invalid for a file or directory of the tree that OSError <e> kept from being read."""
    return config.Invalid(f"{where}: can't be read: {e.strerror or e}")


class _Skip(Exception):
    """A document whose cross-references need one that already failed: check_all says nothing more about it."""


_FOUND = None   # check_all's _Found while it runs: keys() and removed() add to it and carry on; else they raise


def skip_if_failed(*wheres):
    """Stops checking the current document if any of <wheres> (documents it refers to) failed."""
    if _FOUND is not None and any(w in _FOUND.failed for w in wheres):
        raise _Skip()


def skip_if_unbuilt(recipe, built):
    """Stops checking the current launch template if no pipeline that passed builds its <recipe> but one that failed
    may (check_all's maybe_built, any_built): it isn't told no pipeline builds it."""
    if _FOUND is not None and recipe not in built and (_FOUND.any_built or recipe in _FOUND.maybe_built):
        raise _Skip()


def problem(line):
    """An unknown or removed key, or a line naming `local`: added while check_all runs (the check carries on),
    else raised."""
    if _FOUND is None:
        raise config.Invalid(line)
    _FOUND.add(line)


def keys(doc, where, required, optional=()):
    if not isinstance(doc, dict):
        raise config.Invalid(f"{where}: expected a mapping")
    missing = [k for k in required if k not in doc]
    unknown = sorted(set(doc) - set(required) - set(optional)
                     - {k for w, k in (_FOUND.removed if _FOUND else ()) if w == where})
    if unknown and not (missing and _FOUND is None):   # one at a time outside check_all: missing first, as before
        problem(f"{where}: unknown key {', '.join(unknown)}")
    if missing:
        raise config.Invalid(f"{where}: missing {', '.join(missing)}")


def unknown_keys(doc, where, required, optional=()):
    """check_all's early pass over a mapping deeper in a document (a step, a list entry): names its unknown keys, the
    same line keys() gives (so each is named once), and checks nothing else, so they're named whatever problem ends
    the document's check first. Outside check_all it does nothing (keys() still checks them). It raises only as keys()
    does: a TypeError from keys that can't be sorted together (a number beside a string) or joined (one that isn't a
    string), which ends the document as a malformed file."""
    if _FOUND is None or not isinstance(doc, dict):
        return
    unknown = sorted(set(doc) - set(required) - set(optional) - {k for w, k in _FOUND.removed if w == where})
    if unknown:
        problem(f"{where}: unknown key {', '.join(unknown)}")


def entries(v):
    """A list's entries, or none if it isn't one (the check that it's a list comes later)."""
    return v if isinstance(v, list) else []


# The keys of the mappings deeper in a document: (required, optional), for keys() and unknown_keys() alike
PARAM_SPEC_KEYS = (("type",), ("default", "description"))
PHASE_KEYS = (("name", "steps"), ())
STEP_KEYS = (("name", "action", "inputs"), ("onFailure", "timeoutSeconds", "maxAttempts"))
STEP_INPUTS_KEYS = {"ExecuteBash": (("commands",), ()), "Reboot": ((), ("delaySeconds",))}
RECIPE_COMPONENT_KEYS = (("name", "version"), ("parameters",))
RESOLVED_PARAM_KEYS = (("resolve",), ("pin", "field"))
SOURCE_SECRET_KEYS = (("source", "ref", "as"), ())
FROM_SECRET_KEYS = (("from", "as"), ())
FILE_KEYS = (("path",), ("content", "knownHost", "from"))
HOST_KEY_KEYS = (("name", "type"), ())
READ_BACK_KEYS = (("from", "to"), ("type",))
HANDOVER_CHECK_KEYS = (("command",), ())
IDLE_CHECK_KEYS = (("command",), ("maxSkips",))
GITHUB_RUNNER_KEYS = (("app", "register"), ())
WORKER_KEYS = (("vmid", "node", "mac", "address"), ())
AUTHORIZED_KEY_KEYS = (("from", "to", "fromAddresses"), ("type",))
ACL_KEYS = (("user", "role"), ())
POOL_KEYS = (("file", "state"), ())
TEMPLATE_ROW_KEYS = (("node", "vmids"), ())


def early_component(doc, where):
    """A component's parameters, phases, steps and their inputs (unknown_keys)."""
    for i, p in enumerate(entries(doc.get("parameters"))):
        if isinstance(p, dict) and len(p) == 1:
            (pname, spec), = p.items()
            unknown_keys(spec, f"{where}: parameters[{i}] {pname}", *PARAM_SPEC_KEYS)
    for ph in entries(doc.get("phases")):
        unknown_keys(ph, f"{where}: phase", *PHASE_KEYS)
        if not isinstance(ph, dict) or "name" not in ph:
            continue
        for st in entries(ph.get("steps")):
            unknown_keys(st, f"{where}: phase {ph['name']}: step", *STEP_KEYS)
            if isinstance(st, dict) and "name" in st and st.get("action") in STEP_INPUTS_KEYS:
                unknown_keys(st.get("inputs"), f"{where}: phase {ph['name']}: step {st['name']}: inputs",
                             *STEP_INPUTS_KEYS[st["action"]])


def early_recipe(doc, w):
    """A recipe's components and their resolved parameters (unknown_keys)."""
    for c in entries(doc.get("components")):
        unknown_keys(c, f"{w}: component", *RECIPE_COMPONENT_KEYS)
        if isinstance(c, dict) and "name" in c and "version" in c and isinstance(c.get("parameters"), dict):
            for k, val in c["parameters"].items():
                unknown_keys(val, f"{w}: component {c['name']}/{c['version']} {k}", *RESOLVED_PARAM_KEYS)


def early_secrets(sec, w, entry, from_form=True):
    """A secrets list's entries: {source, ref, as}, or (<from_form>, a launch template's) {from, as} (unknown_keys)."""
    for s in entries(sec):
        if isinstance(s, dict) and ("source" in s or from_form):
            unknown_keys(s, f"{w}: {entry}", *(SOURCE_SECRET_KEYS if "source" in s else FROM_SECRET_KEYS))


def early_launch_template(doc, w):
    """A launch template's mappings deeper in, by its kind: a warm pool's rows, authorizedKey, acl, pool and files;
    template VMs' rows; any other's secrets, files, hostKey, readBack, handoverCheck, idleCheck and githubRunner
    (unknown_keys)."""
    refresh = doc.get("refresh")
    if refresh == "template":
        for r in entries(doc.get("templates")):
            unknown_keys(r, f"{w}: templates", *TEMPLATE_ROW_KEYS)
        return
    for f in entries(doc.get("files")):
        unknown_keys(f, f"{w}: file", *FILE_KEYS)
    if refresh == "warm-pool":
        for r in entries(doc.get("workers")):
            unknown_keys(r, f"{w}: worker", *WORKER_KEYS)
        unknown_keys(doc.get("authorizedKey"), f"{w}: authorizedKey", *AUTHORIZED_KEY_KEYS)
        unknown_keys(doc.get("acl"), f"{w}: acl", *ACL_KEYS)
        unknown_keys(doc.get("pool"), f"{w}: pool", *POOL_KEYS)
        return
    early_secrets(doc.get("secrets"), w, "secret")
    for k in entries(doc.get("hostKey")):
        unknown_keys(k, f"{w}: hostKey", *HOST_KEY_KEYS)
    for r in entries(doc.get("readBack")):
        unknown_keys(r, f"{w}: readBack", *READ_BACK_KEYS)
    unknown_keys(doc.get("handoverCheck"), f"{w}: handoverCheck", *HANDOVER_CHECK_KEYS)
    unknown_keys(doc.get("idleCheck"), f"{w}: idleCheck", *IDLE_CHECK_KEYS)
    unknown_keys(doc.get("githubRunner"), f"{w}: githubRunner", *GITHUB_RUNNER_KEYS)


# Keys an earlier pvebakery checked but never used, now refused by name (pre-1.0: no silent ignore), with what to do.
REMOVED = {
    "logDir": "build logs always go to the storage dataset's log/",
    "egress": "pvebakery never enforced it; keep the list in your firewall's own config",
    "nodes": "every image goes to every online node",
    "storage": "images always go to pvebakery.yaml's storage.pve_id",
    "expression": "every pipeline is considered by the daily run",
    "dataVolume": "a recipe's never made one: a guest's data volume is its launch template's dataVolume",
}


def removed(doc, where, *names):
    """Refuses <doc> if it has any of <names> (REMOVED), naming the key, so an old tree fails with what to delete."""
    if not isinstance(doc, dict):
        return
    for k in names:
        if k in doc:
            if _FOUND is not None:
                _FOUND.removed.add((where, k))
            problem(f"{where}: {k} is no longer a key ({REMOVED[k]}): delete it")


def want(cond, where, msg):
    if not cond:
        raise config.Invalid(f"{where}: {msg}")


def is_int(v, lo=None, hi=None):
    return isinstance(v, int) and not isinstance(v, bool) and (lo is None or v >= lo) and (hi is None or v <= hi)


def load_dir(root, kind, versioned, found):
    """{name: doc} or, versioned, {name: {version: doc}}; checks file names, and that each doc's name matches. A file
    that fails is left out, its problem added to <found> (a _Found)."""
    out, base = {}, os.path.join(root, kind)
    if not os.path.isdir(base):
        return out
    for entry in sorted(os.listdir(base)):
        path = os.path.join(base, entry)
        if versioned:
            with found.document(f"{kind}/{entry}"):
                want(os.path.isdir(path) and config.NAME.fullmatch(entry), f"{kind}/{entry}",
                     "expected a directory <name>/")
                versions = sorted(os.listdir(path))
            if f"{kind}/{entry}" in found.failed:
                continue
            for f in versions:
                where = f"{kind}/{entry}/{f}"
                if kind == "components" and config.SEMVER.fullmatch(f) and (os.path.isdir(os.path.join(path, f))
                                                                     or os.path.islink(os.path.join(path, f))):
                    continue   # that version's files (component_files)
                with found.document(where):
                    want(f.endswith(".yml") and config.SEMVER.fullmatch(f[:-4]), where,
                         "file name must be <x.y.z>.yml")
                    doc = read(os.path.join(path, f), where)
                    want(doc.get("name") == entry, where, f"name must be {entry!r}, as its directory")
                    out.setdefault(entry, {})[f[:-4]] = doc
        else:
            where = f"{kind}/{entry}"
            with found.document(where):
                want(entry.endswith(".yml") and config.NAME.fullmatch(entry[:-4]), where,
                     "file name must be <name>.yml")
                doc = read(path, where)
                want(doc.get("name") == entry[:-4], where, f"name must be {entry[:-4]!r}, as its file")
                out[entry[:-4]] = doc
    return out


class _TreeLoader(yaml.SafeLoader):
    """PyYAML's safe loader, strict as the site config's: no aliases, and no key twice in a mapping (PyYAML keeps the
    last one silently)."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.composer.ComposerError(None, None, "aliases aren't allowed", self.peek_event().start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):   # a !!map on a scalar: PyYAML's own clean error
            return super().construct_mapping(node, deep)
        seen = set()
        for k, _ in node.value:
            if k.tag == "tag:yaml.org,2002:merge":
                raise yaml.constructor.ConstructorError(None, None, "merge keys (<<) aren't allowed", k.start_mark)
            key = self.construct_object(k, deep=True)
            if isinstance(key, (str, int, float, bool)) or key is None:
                if key in seen:
                    raise yaml.constructor.ConstructorError(None, None, f"key {key!r} twice", k.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep)


def read(path, where):
    try:
        with open(path, encoding="utf-8") as f:
            loader = _TreeLoader(f)
            try:
                doc = loader.get_single_data()
            finally:
                loader.dispose()
    except OSError as e:   # a dangling symlink, a directory, no permission
        raise unreadable(where, e) from None
    except yaml.YAMLError as e:
        raise config.Invalid(f"{where}: not YAML: {e}") from None
    except UnicodeDecodeError:
        raise config.Invalid(f"{where}: not UTF-8 text") from None
    except (ValueError, KeyError, AttributeError, TypeError) as e:   # an explicit tag on a value it can't be (!!int x)
        raise config.Invalid(f"{where}: not YAML: a tagged value it can't read ({type(e).__name__}: {e})") from None
    except RecursionError:   # PyYAML composes recursively: a few hundred nested [ or { (fuzz_tree_check)
        raise config.Invalid(f"{where}: not YAML: nested too deeply") from None
    want(isinstance(doc, dict), where, "expected a mapping")
    return doc


def check_component(doc, where):
    keys(doc, where, ("name", "schemaVersion", "phases"), ("description", "parameters"))
    early_component(doc, where)
    want(doc["schemaVersion"] in (1.0, "1.0") and doc["schemaVersion"] is not True, where, "schemaVersion must be 1.0")
    params = {}
    for i, p in enumerate(doc.get("parameters") or []):
        pw = f"{where}: parameters[{i}]"
        want(isinstance(p, dict) and len(p) == 1, pw, "each parameter is a one-key mapping {name: {type: …}}")
        (pname, spec), = p.items()
        keys(spec, f"{pw} {pname}", *PARAM_SPEC_KEYS)
        want(spec["type"] == "string", f"{pw} {pname}", "type must be string (AWSTOE's only parameter type)")
        want(isinstance(spec.get("default", ""), str), f"{pw} {pname}",
             "default must be a string (quote it: AWSTOE parameters are strings, and a recipe's values are)")
        want(pname not in params, pw, f"{pname} declared twice")
        params[pname] = spec
    phases = doc["phases"]
    want(isinstance(phases, list) and phases, where, "phases must be a non-empty list")
    seen = []
    for ph in phases:
        keys(ph, f"{where}: phase", *PHASE_KEYS)
        pn = ph["name"]
        pw = f"{where}: phase {pn}"
        want(pn in config.PHASES, pw, f"phase must be one of {', '.join(config.PHASES)}")
        want(pn not in seen, pw, "phase listed twice")
        seen.append(pn)
        want(isinstance(ph["steps"], list) and ph["steps"], pw, "steps must be a non-empty list")
        names = set()
        for st in ph["steps"]:
            keys(st, f"{pw}: step", *STEP_KEYS)
            sw = f"{pw}: step {st['name']}"
            want(isinstance(st["name"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", st["name"]), sw,
                 "step names: letters, digits, _ and - (no spaces)")
            want(st["name"] not in names, sw, "step name used twice in this phase")
            want(st["name"] != "files", sw, "step name 'files' is reserved (the component files' log)")
            names.add(st["name"])
            want(st["action"] in config.ACTIONS, sw,
                 f"action {st['action']!r} not supported ({', '.join(sorted(config.ACTIONS))})")
            want(st.get("onFailure", "Abort") in config.ON_FAILURE, sw,
                 f"onFailure must be one of {', '.join(sorted(config.ON_FAILURE))}")
            want(is_int(st.get("timeoutSeconds", 7200), 1) or st.get("timeoutSeconds") == -1, sw,
                 "timeoutSeconds must be a positive integer or -1")
            want(is_int(st.get("maxAttempts", 1), 1), sw, "maxAttempts must be an integer ≥ 1")
            check_inputs(st["action"], st["inputs"], sw)
            want(st["action"] != "Reboot" or not {"onFailure", "timeoutSeconds", "maxAttempts"} & set(st), sw,
                 "a Reboot step takes no onFailure, timeoutSeconds or maxAttempts (they'd be ignored)")
            for ref in config.PLACEHOLDER.findall(json.dumps(st["inputs"])):
                if ref.startswith("."):   # a Go template ({{.Names}} in a docker or podman --format): left as written
                    continue
                want("." not in ref, sw, f"{{{{ {ref} }}}}: pvebakery has no AWSTOE built-in variables; only a "
                                         "declared parameter is filled in")
                want(ref in params, sw, f"{{{{ {ref} }}}} is not a declared parameter")
    return params


def check_inputs(action, inputs, w):
    """The inputs each action takes. ExecuteBash and Reboot fully; for the file actions each entry needs an absolute
    path, and step_script() uses content, permissions, owner, group, overwrite and recursive (their exact AWSTOE
    schema is checked by `awstoe validate` in CI)."""
    if action == "ExecuteBash":
        keys(inputs, f"{w}: inputs", *STEP_INPUTS_KEYS[action])
        want(isinstance(inputs["commands"], list) and inputs["commands"]
             and all(isinstance(c, str) for c in inputs["commands"]),
             w, "ExecuteBash commands: a non-empty list of strings")
    elif action == "Reboot":
        keys(inputs, f"{w}: inputs", *STEP_INPUTS_KEYS[action])
        want(is_int(inputs.get("delaySeconds", 0), 0), w, "Reboot delaySeconds: an integer ≥ 0")
    else:
        want(isinstance(inputs, list) and inputs, w, f"{action} inputs: a non-empty list")
        for i in inputs:
            want(isinstance(i, dict) and isinstance(i.get("path"), str) and i["path"].startswith("/"), w,
                 f"{action} inputs: each entry has an absolute path")
            if action == "SetFilePermissions":
                want(isinstance(i.get("permissions"), str), w,
                     "SetFilePermissions inputs: each entry has permissions")


def check_ascii_steps(comp, known, w):
    """A VM recipe's steps reach its instances through the guest agent, which takes ASCII only (Instance.exec): each
    step's inputs, with the parameters check can see filled in (the recipe's values, pins and the defaults; a
    `resolve:` source's value only at build time, when Instance.exec refuses it), must be ASCII, so the tree fails
    here rather than mid-build, after earlier steps ran. A component's own files are uploaded as base64 and may hold
    any bytes; a container's steps go through pct exec, which takes any bytes too."""
    def fill(v):
        return config.PLACEHOLDER.sub(lambda m: known.get(m.group(1), m.group(0)), v)

    for ph in comp["phases"]:
        for st in ph["steps"]:
            if st["action"] == "ExecuteBash":
                # The commands' own lines, as the build's ERR trap counts them (the script's line - 2)
                texts = [("its commands", "\n".join(st["inputs"]["commands"]))]
            elif st["action"] == "Reboot":
                continue
            else:
                # Only the keys step_script writes into the script; AWSTOE's others never reach the guest
                texts = [(f"{k} of its {st['action']} entry {n}", i[k]) for n, i in enumerate(st["inputs"], 1)
                         for k in ("path", "content", "permissions", "owner", "group") if isinstance(i.get(k), str)]
            for what, text in texts:
                bad = config.non_ascii(fill(text))
                if bad:
                    raise config.Invalid(f"{w}: phase {ph['name']}: step {st['name']}: non-ASCII character "
                                         f"U+{ord(bad[0]):04X} on line {bad[1]} of {what}, parameters filled in: a "
                                         "VM's guest agent takes ASCII only (a component's own files may hold any "
                                         "bytes)")


def check_ascii_commands(doc, w):
    """A VM launch template's shell commands (healthCheck, launchCommand, handoverCheck, idleCheck) run in the guest
    through its agent, which takes ASCII only (Instance.exec): refused here, before any guest is launched or
    refreshed. A container's go through pct exec, which takes any bytes."""
    hc, ho, ic = doc.get("healthCheck") or {}, doc.get("handoverCheck"), doc.get("idleCheck")
    for what, cmd in (("healthCheck baked", hc.get("baked")), ("healthCheck command", hc.get("command")),
                      ("launchCommand", doc.get("launchCommand")),
                      ("handoverCheck command", ho.get("command") if isinstance(ho, dict) else None),
                      ("idleCheck command", ic.get("command") if isinstance(ic, dict) else None)):
        bad = config.non_ascii(cmd) if isinstance(cmd, str) else None
        if bad:
            raise config.Invalid(f"{w}: {what}: non-ASCII character U+{ord(bad[0]):04X} on line {bad[1]}: a VM's "
                                 "guest agent takes ASCII only")


def check_state(state, path):
    """Per pipeline: its last good build (recipe, sources, built, build, image, securityTried) and/or its last failure
    (failed: recipe, sources, at, stage, security, testSecrets, baked). Raises Invalid on anything else."""
    want(isinstance(state, dict), path, "expected a JSON object")
    for name, rec in state.items():
        w = f"{path}: {name}"
        keys(rec, w, (), ("recipe", "sources", "built", "build", "image", "securityTried", "failed"))
        if "built" in rec or "recipe" in rec or "sources" in rec:
            keys({k: rec[k] for k in ("recipe", "sources", "built", "build", "image", "securityTried") if k in rec},
                 w, ("recipe", "sources", "built"), ("build", "image", "securityTried"))
            want(isinstance(rec["recipe"], str) and isinstance(rec["sources"], dict), w,
                 "recipe a string, sources an object")
            check_time(rec["built"], w, "built")
            want(is_int(rec.get("build", 1), 1), w, "build: a positive integer")
            want(isinstance(rec.get("securityTried", {}), dict), w, "securityTried: {package: version}")
        if "failed" in rec:
            f = rec["failed"]
            keys(f, f"{w}: failed", ("recipe", "sources", "at", "stage"), ("security", "testSecrets", "baked"))
            want(isinstance(f.get("baked", ""), str), w, "failed: baked: the baked checks' hash")
            want(isinstance(f["recipe"], str) and isinstance(f["sources"], dict), w, "failed: recipe, sources")
            want(isinstance(f.get("security", {}), dict), w, "failed: security: {package: version}")
            want(isinstance(f.get("testSecrets", {}), dict) and all(isinstance(v, bool) for v in
                 f.get("testSecrets", {}).values()), w, "failed: testSecrets: {name: present}")
            check_time(f["at"], w, "failed at")


def check_time(v, w, what):
    try:
        t = times.parse_time(v)
    except (TypeError, ValueError):
        raise config.Invalid(f"{w}: {what} must be YYYY-MM-DDTHH:MMZ (UTC)") from None
    # A value without a zone is one written before times were UTC: the node's local time (read_time).
    want(t.utcoffset() in (None, datetime.timedelta(0)), w,
         f"{what} is UTC (…Z), or the node's local time without an offset if written before times were UTC")


def memory_short(t, name):
    """(parent kind, why) when pipeline <name> of the loaded tree <t> runs its test instance on less memory than its
    parent's CVE scanner needs (CveScanner.memory), else None. check_all refuses it for a VM parent, where the scan
    was seen killed out of memory and taking the guest agent with it; memory_warnings names it for a container
    parent, whose scan passed in a 1024 MiB test container (measured 2026-12-11): a container's memory limit counts
    differently, and a scan killed there is recorded as failed anyway."""
    doc = t["pipelines"][name]
    rn, _, rv = str(doc["recipe"]).partition("/")
    parent = t["recipes"][rn][rv]["parent"]
    p = parentdefs.BUILTIN.get(parent)
    sc = parentdefs.SCANNERS.get(p.scanner) if p else None
    mem = t["infrastructure"][doc["infrastructure"]]["memoryMiB"]
    if sc is None or mem >= sc.memory:
        return None
    return p.kind, (f"infrastructure/{doc['infrastructure']}.yml's memoryMiB {mem} is under {sc.memory}, the least "
                    f"for parent {parent}'s test instance: {sc.memory_why}")


def memory_warnings(t):
    """`check`'s warnings for the loaded tree <t>: each pipeline on a container parent whose test instance has less
    memory than its CVE scanner needs (memory_short)."""
    out = []
    for name in sorted(t["pipelines"]):
        short = memory_short(t, name)
        if short and short[0] != "vm":
            out.append(f"pipelines/{name}.yml: {short[1]} (a container's scan passed with less; if it's killed, its "
                       f"CVEs are recorded as unknown)")
    return out


def check_all(root):
    """Validate every file and reference; returns the loaded tree. Raises Problems naming every problem it found, as a
    linter does: in each document, every removed key, every unknown key at its top level, in its mappings checked
    first (a pipeline's schedule, a distribution's lifecycle, a network, a healthCheck, a dataVolume) and deeper in (a
    component's steps, a list's entries, a githubRunner: the early_* passes), and its first other problem, which ends
    that document's check. An unknown key is still named only if the document's top level has every key it needs.
    A document whose cross-references need one that failed isn't checked further (_Skip)."""
    global _FOUND
    found = _FOUND = _Found()
    try:
        t = _check_all(root, found)
    finally:
        _FOUND = None
    if found.lines:
        raise Problems(found.lines)
    return t


def _check_all(root, found):
    t = {k: load_dir(root, k, k in ("components", "recipes"), found)
         for k in ("components", "recipes", "infrastructure", "distribution", "pipelines", "launch-templates")}
    params = {}
    for name, versions in t["components"].items():
        for v, doc in versions.items():
            with found.document(f"components/{name}/{v}.yml"):
                params[(name, v)] = check_component(doc, f"components/{name}/{v}.yml")
    # A version whose .yml failed still has it: its files aren't "for a version with no .yml"
    failed = {tuple(f[len("components/"):-len(".yml")].split("/"))
              for f in found.failed if f.startswith("components/") and f.endswith(".yml")}
    t["component_files"] = {}
    with found.document("components/"):
        t["component_files"] = component_files(root, set(params) | failed, found)

    for name, versions in t["recipes"].items():
        for v, doc in versions.items():
            w = f"recipes/{name}/{v}.yml"
            with found.document(w):
                removed(doc, w, "dataVolume")
                keys(doc, w, ("name", "version", "kind", "parent", "components", "rootDiskGiB"),
                     ("description", "baselineSkip", "keepSnapd", "keepAutoUpdates", "keepCockpit",
                      "keepKdump", "expectsSecrets", "agentPermissive"))
                early_recipe(doc, w)
                want(doc["version"] == v, w, f"version must be {v}, as its file name")
                want(doc["kind"] in ("vm", "lxc"), w, "kind must be vm or lxc")
                want(config.PARENTS.get(doc["parent"]) == doc["kind"], w,
                     f"parent must be a {doc['kind']} parent: "
                     f"{', '.join(p for p, k in config.PARENTS.items() if k == doc['kind'])}")
                want(is_int(doc["rootDiskGiB"], 1), w, "rootDiskGiB must be a positive integer")
                if "keepSnapd" in doc:
                    want(isinstance(doc["keepSnapd"], bool), w, "keepSnapd must be true or false")
                    snapd = [p for p, d in parentdefs.BUILTIN.items() if d.snapd]
                    want(doc["parent"] not in parentdefs.BUILTIN or parentdefs.BUILTIN[doc["parent"]].snapd, w,
                         f"keepSnapd: parent {doc['parent']} has no snapd to keep (only {', '.join(snapd) or 'none'})")
                if "keepAutoUpdates" in doc:
                    want(isinstance(doc["keepAutoUpdates"], bool), w, "keepAutoUpdates must be true or false")
                # Only the rpm family's VM seal masks cockpit.socket and kdump.service (instance.vm_seal)
                el = [p for p, d in parentdefs.BUILTIN.items() if d.family == "rpm" and d.kind == "vm"]
                for flag, what in (("keepCockpit", "cockpit"), ("keepKdump", "kdump")):
                    if flag in doc:
                        want(isinstance(doc[flag], bool), w, f"{flag} must be true or false")
                        want(doc["parent"] not in parentdefs.BUILTIN or doc["parent"] in el, w,
                             f"{flag}: parent {doc['parent']} has no {what} mask to skip "
                             f"(only {', '.join(el) or 'none'})")
                skips = doc.get("baselineSkip", [])
                want(isinstance(skips, list), w, "baselineSkip must be a list of path patterns")
                for pat in skips:
                    why = config.skip_pattern_problem(pat)
                    want(why is None, w, f"baselineSkip: {pat!r}: {why}")
                check_expects_secrets(doc.get("expectsSecrets", []), w)
                if "agentPermissive" in doc:   # only EL's VM agent is made permissive (instance.EL_AGENT)
                    want(isinstance(doc["agentPermissive"], bool), w, "agentPermissive must be true or false")
                    el = [p for p, d in parentdefs.BUILTIN.items() if d.family == "rpm" and d.kind == "vm"]
                    want(doc["parent"] not in parentdefs.BUILTIN or doc["parent"] in el, w,
                         f"agentPermissive: parent {doc['parent']}'s agent isn't made permissive "
                         f"(only {', '.join(el) or 'none'})")
                want(isinstance(doc["components"], list) and doc["components"], w,
                     "components must be a non-empty list")
                for c in doc["components"]:
                    keys(c, f"{w}: component", *RECIPE_COMPONENT_KEYS)
                    cw = f"{w}: component {c['name']}/{c['version']}"
                    skip_if_failed(f"components/{c['name']}", f"components/{c['name']}/{c['version']}.yml")
                    want((c["name"], str(c["version"])) in params, cw, "no such component version")
                    declared = params[(c["name"], str(c["version"]))]
                    given = c.get("parameters") or {}
                    want(isinstance(given, dict), cw, "parameters must be a mapping")
                    for k, val in given.items():
                        want(k in declared, cw, f"parameter {k} is not declared by the component")
                        if isinstance(val, dict):
                            keys(val, f"{cw} {k}", *RESOLVED_PARAM_KEYS)
                            want(val["resolve"] in config.RESOLVABLE, f"{cw} {k}",
                                 f"resolve: {val['resolve']!r} isn't one of pvebakery.yaml's sources "
                                 f"({', '.join(sorted(config.RESOLVABLE)) or 'it declares none'})")
                            want(isinstance(val.get("pin", ""), str), f"{cw} {k}", "pin must be a string")
                            fields = config.RESOLVABLE[val["resolve"]]
                            want(val.get("field", "version") in fields, f"{cw} {k}",
                                 f"field must be one of {', '.join(fields)} for {val['resolve']}")
                            want(not ("pin" in val and "field" in val), f"{cw} {k}", "pin and field don't go together")
                        else:
                            want(isinstance(val, str), f"{cw} {k}",
                                 "a value is a string or {resolve: <source>[, field: <field> | pin: <version>]}")
                    for k, spec in declared.items():
                        want(k in given or "default" in spec, cw, f"parameter {k} has no default and no value")
                    if doc["kind"] == "vm":
                        # As component_params fills them, less an unpinned resolve: (its value comes at build time,
                        # never the default it replaces)
                        known = {k: spec["default"] for k, spec in declared.items() if "default" in spec}
                        for k, val in given.items():
                            if isinstance(val, str) or "pin" in val:
                                known[k] = val if isinstance(val, str) else val["pin"]
                            else:
                                known.pop(k, None)
                        check_ascii_steps(t["components"][c["name"]][str(c["version"])], known, cw)

    for name, doc in t["infrastructure"].items():
        w = f"infrastructure/{name}.yml"
        with found.document(w):
            removed(doc, w, "logDir")
            removed(doc.get("network"), f"{w}: network", "egress")
            keys(doc, w, ("name", "node", "cores", "memoryMiB", "vmidRange", "network", "terminateOnFailure"),
                 ("description", "preferredNode"))
            check_network(doc["network"], w, ("bridge", "vlan"))
            want(doc["node"] == "runner"
                 or (isinstance(doc["node"], str) and config.NODE_NAME.fullmatch(doc["node"])), w,
                 "node: a node name, or runner")
            want("preferredNode" not in doc or (doc["node"] == "runner" and isinstance(doc["preferredNode"], str)
                                                and config.NODE_NAME.fullmatch(doc["preferredNode"])), w,
                 "preferredNode: a node name, only with node: runner (the fallback)")
            want(is_int(doc["cores"], 1) and is_int(doc["memoryMiB"], 256), w, "cores ≥ 1, memoryMiB ≥ 256")
            r = doc["vmidRange"]
            want(isinstance(r, list) and len(r) == 2 and all(is_int(x, 100, 999999999) for x in r) and r[0] < r[1], w,
                 "vmidRange: [first, last] VMIDs")
            want(isinstance(doc["terminateOnFailure"], bool), w, "terminateOnFailure must be true or false")

    for name, doc in t["distribution"].items():
        w = f"distribution/{name}.yml"
        with found.document(w):
            removed(doc, w, "nodes", "storage")
            keys(doc, w, ("name",), ("description", "lifecycle"))
            if "lifecycle" in doc:   # optional: no file setting keep means DEFAULT_KEEP (distribution.py)
                keys(doc["lifecycle"], f"{w}: lifecycle", (), ("keep", "recycleDays"))
                if "keep" in doc["lifecycle"]:
                    want(is_int(doc["lifecycle"]["keep"], 2), w, "lifecycle keep ≥ 2 (the previous version stays)")
                if "recycleDays" in doc["lifecycle"]:   # optional: recycle.DAYS_DEFAULT
                    want(is_int(doc["lifecycle"]["recycleDays"], 0, 365), w,
                         "lifecycle recycleDays: 0 to 365 (0: no recycle bin)")

    built = {}   # recipe name -> kind, for each recipe a pipeline builds
    building = {}   # recipe name -> the version its pipeline builds (launched_version)
    unpublished = {}   # recipe name -> its pipeline's file, for each whose lifecycle.keep is 0
    for name, doc in t["pipelines"].items():
        w = f"pipelines/{name}.yml"
        with found.document(w):
            removed(doc.get("schedule"), f"{w}: schedule", "expression")   # before anything that can end the check
            keys(doc, w, ("name", "recipe", "infrastructure", "distribution", "schedule", "enabled"),
                 ("description", "testSecrets", "lifecycle"))
            early_secrets(doc.get("testSecrets"), w, "testSecrets entry", from_form=False)
            s = doc["schedule"]
            keys(s, f"{w}: schedule", ("startCondition", "maxAgeDays"))
            want(s["startCondition"] in ("dependency-updates-available", "expression-match-only"), w,
                 "startCondition: dependency-updates-available or expression-match-only")
            want(is_int(s["maxAgeDays"], 1, 30), w, "maxAgeDays: 1 to 30 (at least monthly)")
            want(isinstance(doc["enabled"], bool), w, "enabled must be true or false")
            if "lifecycle" in doc:   # optional: this recipe's own keep (distribution.recipe_keep)
                keys(doc["lifecycle"], f"{w}: lifecycle", (), ("keep",))
                if "keep" in doc["lifecycle"]:
                    want(is_int(doc["lifecycle"]["keep"], 0), w,
                         "lifecycle keep ≥ 0 (0: build and test only, no image is published)")
            # A VM name or container hostname: 63 at most. Checked with a 4-digit build number (pipeline.next_build:
            # one counter per recipe, never reset), which a recipe built every day reaches only after 27 years:
            # enough that a longer one isn't worth refusing names that fit today
            inst = f"{config.INSTANCE_PREFIX}-{name}-9999-build"
            want(len(inst) <= 63, w, f"its build instances' names ({inst}) would pass 63 characters: shorten the "
                                     f"pipeline's name or naming.instance_prefix")
            ts = doc.get("testSecrets") or []
            want(isinstance(ts, list), w, "testSecrets: a list")
            for s in ts:   # checked as a launch template's secrets are, but no {from, as} form
                if isinstance(s, dict) and "source" in s:
                    keys(s, f"{w}: testSecrets entry", *SOURCE_SECRET_KEYS)
                    want(isinstance(s.get("source"), str) and s["source"] in config.SECRET_SOURCES, w,
                         f"testSecrets: source {s.get('source')!r} isn't one of pvebakery.yaml's secrets.sources "
                         f"({', '.join(sorted(config.SECRET_SOURCES)) or 'it declares none'})")
                    want(secret_ref_problem(s.get("ref")) is None, w,
                         f"testSecrets: {s.get('as')}'s ref {secret_ref_problem(s.get('ref'))}")
                want(testsecret_entry(s) is not None, w,
                     f"testSecrets: names of files in {guest.SECRETS_DIR}/ (or {{source: <secrets.sources name>, "
                     "ref: <ref>, as: <name>}), never values")
            want(len({testsecret_entry(s)[-1] for s in ts}) == len(ts), w, "testSecrets: each name once")
            rn, _, rv = str(doc["recipe"]).partition("/")
            skip_if_failed(f"recipes/{rn}", f"recipes/{rn}/{rv}.yml", f"infrastructure/{doc['infrastructure']}.yml",
                           f"distribution/{doc['distribution']}.yml")
            want(rv in t["recipes"].get(rn, {}), w, f"recipe {doc['recipe']} doesn't exist (<name>/<x.y.z>)")
            want(rn not in built, w, f"recipe {rn} already has a pipeline")
            built[rn] = t["recipes"][rn][rv]["kind"]
            if (doc.get("lifecycle") or {}).get("keep") == 0:
                unpublished[rn] = w
            building[rn] = rv
            want(doc["infrastructure"] in t["infrastructure"], w, f"no infrastructure/{doc['infrastructure']}.yml")
            want(doc["distribution"] in t["distribution"], w, f"no distribution/{doc['distribution']}.yml")
            short = memory_short(t, name)
            want(short is None or short[0] != "vm", w, short and short[1])
    # A recipe a pipeline that failed may build: a launch template of it isn't told no pipeline does (skip_if_unbuilt)
    found.maybe_built = {str(d.get("recipe")).partition("/")[0] for n, d in t["pipelines"].items()
                         if f"pipelines/{n}.yml" in found.failed}
    found.any_built = any(f.startswith("pipelines/") and f[len("pipelines/"):-len(".yml")] not in t["pipelines"]
                          for f in found.failed)   # a pipeline file that didn't load: it may build any recipe, so
    # no launch template in the tree is told no pipeline builds its recipe

    vmids = {}
    ranges = [tuple(i["vmidRange"]) for n, i in t["infrastructure"].items()
              if f"infrastructure/{n}.yml" not in found.failed]
    hostnames = {}   # hostname: its launch template's, so two can't share one
    pools = []
    for name, doc in t["launch-templates"].items():
        w = f"launch-templates/{name}.yml"
        with found.document(w):
            rn = str(doc.get("recipe")) if isinstance(doc, dict) else ""
            want(rn not in unpublished, w, f"recipe {rn}'s images aren't published ({unpublished.get(rn)}: lifecycle "
                                           "keep 0), so no guest can be made from one, even with the template "
                                           "disabled: set keep to 1 or more, or delete the template")
            if isinstance(doc, dict) and doc.get("refresh") == "warm-pool":
                check_warm_pool(doc, w, built, vmids, ranges, t["recipes"])
                pools.append((w, doc))
                continue
            if isinstance(doc, dict) and doc.get("refresh") == "template":
                check_template(doc, w, built, vmids, ranges, t["recipes"])
                continue
            keys(doc, w, ("name", "recipe", "refresh", "vmids", "node", "cores", "memoryMiB", "network", "healthCheck",
                          "enabled"), ("description", "dataVolume", "secrets", "pin", "ha", "replicate",
                                       "refreshWindow", "files", "readBack", "launchCommand", "rootDiskGiB",
                                       "guestName", "hostKey", "replaces", "githubRunner", "haRule", "launchHook",
                                       "handoverCheck", "hostname", "swapMiB", "secretRotation", "idleCheck",
                                       "onDemand", "secretsSuppliedElsewhere", "cpuUnits"))
            # The nested mappings' keys before the rest, so an unknown one is named whatever else fails
            early_launch_template(doc, w)
            check_network(doc["network"], w, ("bridge", "vlan", "address"), ("mac", "macs", "gateway"))
            check_health(doc, w)
            check_volume(doc.get("dataVolume"), w)
            rw = doc.get("refreshWindow")
            want(rw is None or (re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", str(rw))
                                and rw.split("-")[0] != rw.split("-")[1]), w,
                 "refreshWindow: HH:MM-HH:MM (pvebakery.yaml's timezone, else the node's local time), start and end "
                 "different")
            want(isinstance(doc.get("ha", False), bool) and isinstance(doc.get("replicate", False), bool), w,
                 "ha, replicate: true or false")
            want(not (doc.get("ha") and not doc.get("replicate")), w,
                 "ha needs replicate: HA can only start a guest on a node that has its disks")
            skip_if_unbuilt(doc["recipe"], built)
            want(doc["recipe"] in built, w, f"no pipeline builds recipe {doc['recipe']}")
            check_agent_permissive(doc, w, t["recipes"])
            # An LXC recipe's guest is a container: same identity only (a two-slots container would never be refreshed;
            # a warm pool and a template are VMs).
            lxc = built[doc["recipe"]] == "lxc"
            want(doc["refresh"] in ("two-slots", "same-identity"), w,
                 "refresh: two-slots or same-identity (warm-pool and template have their own checks)")
            want(not (lxc and doc["refresh"] == "two-slots"), w,
                 "refresh: same-identity for a container (a two-slots container is made once and never refreshed)")
            # A VM's second disk has no backup=0, so its backups hold it already
            want(lxc or "backup" not in (doc.get("dataVolume") or {}), w,
                 "dataVolume: backup: an LXC launch template's (a VM's backups include its data volume already)")
            # On demand: off between uses, started only by a refresh asked for by name (launch.refresh), so never at
            # boot and never by HA (whose requested state `started` would start it again).
            od = doc.get("onDemand", False)
            want(isinstance(od, bool), w, "onDemand: true or false")
            want(not od or (not lxc and doc["refresh"] == "same-identity"), w,
                 "onDemand: same-identity VMs only (a refresh by name swaps one onto a fresh root disk)")
            want(not (od and doc.get("ha")), w,
                 "onDemand: not with ha (HA's requested state `started` would start the guest whenever it's stopped)")
            # Neither would do anything: the scheduled run leaves an onDemand guest alone (no rotation check), and a
            # refresh by name ignores the window and applies a changed secret anyway
            want(not (od is True and "secretRotation" in doc), w,
                 "secretRotation: not with onDemand (the scheduled run never checks its secrets; a refresh by name "
                 "applies a changed one)")
            want(not (od is True and "refreshWindow" in doc), w,
                 "refreshWindow: not with onDemand (only a refresh by name changes the guest, and it ignores the "
                 "window)")
            n = 2 if doc["refresh"] == "two-slots" else 1
            want(isinstance(doc["vmids"], list) and len(doc["vmids"]) == n
                 and all(is_int(v, 100, 999999999) for v in doc["vmids"]),
                 w, f"vmids: {n} VMID(s) for {doc['refresh']}")
            for v in doc["vmids"]:
                want(v not in vmids, w, f"VMID {v} is also {vmids.get(v)}'s")
                want(not any(a <= v <= b for a, b in ranges), w, f"VMID {v} is in a build instance range")
                vmids[v] = name
            check_name_length(doc, w, doc["vmids"])
            want(isinstance(doc["node"], str) and config.NODE_NAME.fullmatch(doc["node"]), w,
                 "node: the guest's home node")
            want(is_int(doc["cores"], 1) and is_int(doc["memoryMiB"], 256), w, "cores ≥ 1, memoryMiB ≥ 256")
            check_cpu_units(doc, w)
            # A container's swap: 0 keeps its tmpfs secrets and its processes' memory off the node's swap. Left out,
            # Proxmox's default (512 MiB) and no drift on it; a VM's swap is its own guest's.
            sw = doc.get("swapMiB")
            want(sw is None or (lxc and is_int(sw, 0)), w, "swapMiB: an LXC launch template's, an integer ≥ 0")
            gw = doc["network"].get("gateway")
            want(gw is None or ipv4(gw), w, "gateway: a.b.c.d")
            want(gw is None or doc["network"]["address"] != "dhcp", w,
                 "gateway: only with a static address (DHCP gives one)")
            # Two slots hand the volume over (twoslots.handover_data): the new slot is checked with healthCheck.baked
            # alone before it has the volume, and a key read back has its own handover, which the two would race.
            want(not (doc["refresh"] == "two-slots" and doc.get("dataVolume")
                      and not (doc.get("healthCheck") or {}).get("baked")), w,
                 "dataVolume: a two-slots template's needs healthCheck.baked (the new slot is checked with it alone "
                 "before the volume moves over)")
            want(not (doc["refresh"] == "two-slots" and doc.get("dataVolume") and doc.get("readBack")), w,
                 "dataVolume: not with readBack (each has its own handover)")
            pin, ext = doc.get("pin"), distribution.LXC_EXT if lxc else ".qcow2"
            want(pin is None
                 or ((distribution.image_key(str(pin)) or ("",))[0] == doc["recipe"] and str(pin).endswith(ext)), w,
                 f"pin: an image file of recipe {doc['recipe']}, "
                 f"{config.IMAGE_PREFIX}-{doc['recipe']}-<x.y.z>-<n>{ext}")
            check_host_key(doc.get("hostKey"), lxc, w)
            # hostname: a singleton container's own name at a fresh launch (`web`, not `web-101`), instead of
            # <guestName>-<vmid>; a same-identity refresh keeps the container's config, so it only matters at a launch.
            hn = doc.get("hostname")
            want(hn is None or (lxc and doc["refresh"] == "same-identity" and isinstance(hn, str)
                                and re.fullmatch(r"[a-z][a-z0-9-]{0,40}[a-z0-9]", hn)), w,
                 "hostname: a same-identity LXC launch template's, 2-42 lower-case letters, digits and hyphens, "
                 "starting with a letter")
            if isinstance(hn, str):
                want(hn not in hostnames, w, f"hostname: {hn} is also {hostnames.get(hn)}'s")
                hostnames[hn] = name
            want(not (lxc and doc.get("readBack")), w,
                 "readBack: not for a container (it's for a VM's two-slots guests)")
            hook = doc.get("launchHook")
            want(hook is None or (lxc and doc["refresh"] == "same-identity"
                                  and re.fullmatch(r"[a-z][a-z0-9-]{0,40}", str(hook))
                                  and os.path.isfile(os.path.join(root, "launch-hooks", f"{hook}.sh"))), w,
                 "launchHook: a same-identity container's, the name of launch-hooks/<name>.sh "
                 "(run on its node as root)")
            a = doc["network"]["address"]
            want(a == "dhcp" or ipv4(a, prefix=True), w, "address: dhcp or a.b.c.d/nn")
            want(a == "dhcp" or doc["refresh"] != "two-slots", w,
                 "address: dhcp for two-slots (both slots run side by side at a swap: "
                 "one static address would be on both)")
            macs = doc["network"].get("macs")
            want(macs is None or (doc["refresh"] == "two-slots" and "mac" not in doc["network"]
                                  and isinstance(macs, list)
                                  and len(macs) == 2 and all(isinstance(m, str) for m in macs)
                                  and len(set(macs)) == 2), w,
                 "macs: two-slots only, one per VMID in the same order, different (two slots run side by side at a "
                 "swap), instead of mac")
            want(not (doc["refresh"] == "two-slots" and "mac" in doc["network"]), w,
                 "mac: not for two-slots (both slots would have it): macs, one per VMID")
            for m in macs or [doc["network"].get("mac", "00:00:00:00:00:00")]:
                want(re.fullmatch(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", str(m)), w, "mac: upper-case XX:XX:XX:XX:XX:XX")
            check_guest_name(doc, w)
            sec = doc.get("secrets") or []
            want(isinstance(sec, list), w, "secrets: a list")
            for s in sec:
                if isinstance(s, dict) and "source" in s:
                    keys(s, f"{w}: secret", *SOURCE_SECRET_KEYS)
                    want(isinstance(s.get("source"), str) and s["source"] in config.SECRET_SOURCES, w,
                         f"secrets: source {s.get('source')!r} isn't one of pvebakery.yaml's secrets.sources "
                         f"({', '.join(sorted(config.SECRET_SOURCES)) or 'it declares none'})")
                    want(secret_ref_problem(s.get("ref")) is None, w,
                         f"secrets: {s.get('as')}'s ref {secret_ref_problem(s.get('ref'))}")
                elif isinstance(s, dict):
                    keys(s, f"{w}: secret", *FROM_SECRET_KEYS)
                want(secret_source(s) is not None, w,
                     f"secrets: names of files in {guest.SECRETS_DIR}/ (or {{from: <path under it>, as: <name>}}, or "
                     "{source: <secrets.sources name>, ref: <ref>, as: <name>}), never values")
            want(len({secret_source(s)[-1] for s in sec}) == len(sec), w, "secrets: each name in the guest once")
            for s in sec:   # the baseline skips <config_dir>/secrets/*, but never an entry named like code (match_skip)
                name = secret_source(s)[-1]
                want(not config.CODE_DIR.fullmatch(name), w,
                     f"secrets: {name} is named like a directory of code (bin, sbin, lib, lib32, lib64, libx32, "
                     f"libexec), which the integrity baseline never skips: every audit would report it")
            want(doc.get("secretRotation") is None or doc["secretRotation"] in ROTATION_MODES, w,
                 "secretRotation: auto, notify or manual (left out: auto for two-slots, notify for same-identity "
                 "and for two-slots with a dataVolume)")
            check_files(doc.get("files"), w)
            rb = doc.get("readBack") or []
            want(isinstance(rb, list), w, "readBack: a list")
            for r in rb:
                keys(r, f"{w}: readBack", *READ_BACK_KEYS)
                want(GUEST_PATH.fullmatch(str(r["from"])) and FLAT_NAME.fullmatch(str(r["to"]))
                     and str(r["to"]).endswith("-active.pub"), w,
                     f"readBack: from an absolute path in the guest, to a <name>-active.pub in {guest.SECRETS_DIR}/ "
                     "(a key read back from a guest never overwrites any other file there)")
                check_key_type(r.get("type", sshkeys.DEFAULT), w, "readBack: type")
            want(not rb or doc["refresh"] == "two-slots", w,
                 "readBack: two-slots only (the new slot's key replaces the old one's at the swap)")
            # The old slot is stopped only once the new one has used its key (Guest.handover)
            hc = doc.get("handoverCheck")
            want(bool(rb) == (hc is not None), w,
                 "handoverCheck: with readBack, and only then (the command that shows the new slot's key is taken: the "
                 "old slot is stopped only once it passes)")
            if isinstance(hc, dict):
                keys(hc, f"{w}: handoverCheck", *HANDOVER_CHECK_KEYS)
                want(isinstance(hc.get("command"), str) and hc["command"], w, "handoverCheck: command, a shell command")
            else:
                want(hc is None, w, "handoverCheck: {command: <a shell command>}")
            # Asked in the running guest before a refresh stops or swaps it (idlecheck.idle_gate)
            ic = doc.get("idleCheck")
            if isinstance(ic, dict):
                keys(ic, f"{w}: idleCheck", *IDLE_CHECK_KEYS)
                want(isinstance(ic.get("command"), str) and ic["command"].strip(), w,
                     "idleCheck: command, a shell command that exits 0 when the guest is idle")
                want(ic.get("maxSkips") is None or is_int(ic["maxSkips"], 1, 365), w,
                     "idleCheck: maxSkips, the refresh windows a busy guest waits before a warning: 1 to 365 "
                     "(default 7)")
            else:
                want(ic is None, w, "idleCheck: {command: <a shell command>, maxSkips: <windows, default 7>}")
            want(doc.get("launchCommand") is None
                 or (isinstance(doc["launchCommand"], str) and doc["launchCommand"]), w,
                 "launchCommand: a shell command")
            want(doc.get("rootDiskGiB") is None or is_int(doc["rootDiskGiB"], 1), w, "rootDiskGiB: a positive integer")
            check_runner_keys(doc, w, lxc)
            if not lxc:
                check_ascii_commands(doc, w)
            want(isinstance(doc["enabled"], bool), w, "enabled must be true or false")
            check_supplied_secrets(doc, w, t["recipes"], building, found.failed)   # last: it reads the recipe
    for w, doc in pools:
        with found.document(w):
            skip_if_failed(f"launch-templates/{doc['dispatcher']}.yml")
            d = t["launch-templates"].get(doc["dispatcher"])
            want(d is not None and d["refresh"] == "two-slots" and d["recipe"] == doc["recipe"], w,
                 "dispatcher: a two-slots launch template of the same recipe (its active slot drives the pool)")
    check_layout(root)
    return t


TREE_DIRS = ("components", "recipes", "infrastructure", "distribution", "pipelines", "launch-templates",
             "launch-hooks")


def check_layout(root):
    """Nothing of the pipeline's on `local`, as a storage or a path (LOCAL_NAMES), in the tree's definition
    directories (TREE_DIRS): only those, so a tree inside a repository with tests, docs or tooling beside it is
    checked as itself."""
    for top in TREE_DIRS:
        for d, dirs, files in os.walk(os.path.join(root, top)):
            dirs[:] = sorted(x for x in dirs if x != "__pycache__")
            for f in sorted(files):
                if f.endswith(".md"):
                    continue
                path = os.path.join(d, f)
                try:
                    with open(path, encoding="utf-8") as fh:
                        lines = fh.read().splitlines()
                except (UnicodeDecodeError, OSError):
                    continue   # not text (a gz): it names no path
                for i, line in enumerate(lines, 1):
                    if line.lstrip().startswith("#"):
                        continue
                    if config.LOCAL_NAMES.search(line):
                        problem(f"{os.path.relpath(path, root)}:{i}: names `local` as a storage or /var/lib/vz: the "
                                f"pipeline keeps everything in {config.STORAGE}")


def check_agent_permissive(doc, w, recipes):
    """A launch template that starts guests (two slots, same identity, a warm pool) drives each one through its guest
    agent (its health check at least, which every such template has): refused for a recipe a version of which sets
    agentPermissive: false, whose guests' agent refuses guest-exec (instance.AGENT_CONFINED). A template one, which
    only makes Proxmox templates and never starts them, may use it."""
    confined = sorted(v for v, r in (recipes.get(doc.get("recipe")) or {}).items()
                      if isinstance(r, dict) and r.get("agentPermissive") is False)
    want(not confined, w, f"recipe {doc.get('recipe')} {', '.join(confined)} sets agentPermissive: false, so its "
         "guests' agent refuses guest-exec, which this launch template runs its health check and the rest through "
         "(only a template launch template, refresh: template, may use it)")


def check_vm_recipe(doc, w, recipes, why):
    """<doc>'s recipe is a VM's in every version. A version whose kind is missing or unknown has failed already
    (skip_if_failed): not named again here."""
    versions = recipes.get(doc["recipe"], {})
    skip_if_failed(*(f"recipes/{doc['recipe']}/{v}.yml" for v, r in versions.items()
                     if r.get("kind") not in ("vm", "lxc")))
    want(all(r.get("kind") == "vm" for r in versions.values()), w, f"recipe: a vm recipe ({why})")


def check_warm_pool(doc, w, built, vmids, ranges, recipes):
    """A warm pool: one row per worker, each made from the image, set up, shut
    down cleanly, snapshotted `clean` and started; its dispatcher (a two-slots template) holds the pool's key and
    gets the list. No HA, no replication: disposable, pinned to their node."""
    keys(doc, w, ("name", "recipe", "refresh", "dispatcher", "workers", "cores", "memoryMiB", "network",
                  "authorizedKey", "pool", "acl", "healthCheck", "enabled"),
         ("description", "files", "launchCommand", "rootDiskGiB", "pin", "guestName", "hostKeyType", "cpuUnits"))
    early_launch_template(doc, w)   # nested keys first (check_all)
    check_network(doc["network"], w, ("bridge", "vlan", "address"))
    check_health(doc, w)
    check_guest_name(doc, w)
    skip_if_unbuilt(doc["recipe"], built)
    want(doc["recipe"] in built, w, f"no pipeline builds recipe {doc['recipe']}")
    check_vm_recipe(doc, w, recipes, "workers are VMs, reset by snapshot rollback")
    check_agent_permissive(doc, w, recipes)
    want(is_int(doc["cores"], 1) and is_int(doc["memoryMiB"], 256), w, "cores ≥ 1, memoryMiB ≥ 256")
    check_cpu_units(doc, w)
    want(doc["network"]["address"] == "dhcp", w, "address: dhcp (each worker's address is its row's reservation)")
    rows = doc["workers"]
    want(isinstance(rows, list) and rows, w, "workers: one row per worker")
    macs, addrs = set(), set()
    for r in rows:
        keys(r, f"{w}: worker", *WORKER_KEYS)
        v = r["vmid"]
        want(is_int(v, 100, 999999999), w, f"worker vmid: a VMID, got {v!r}")
        want(v not in vmids, w, f"VMID {v} is also {vmids.get(v)}'s")
        want(not any(a <= v <= b for a, b in ranges), w, f"VMID {v} is in a build instance range")
        vmids[v] = doc["name"]
        want(isinstance(r["node"], str) and config.NODE_NAME.fullmatch(r["node"]), w, "worker node: its home node")
        want(re.fullmatch(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", str(r["mac"])) and r["mac"] not in macs, w,
             "worker mac: upper-case XX:XX:XX:XX:XX:XX, one each")
        want(ipv4(r["address"]) and r["address"] not in addrs, w,
             "worker address: its reserved a.b.c.d, one each")
        macs.add(r["mac"])
        addrs.add(r["address"])
    check_name_length(doc, w, [r["vmid"] for r in rows])
    ak = doc["authorizedKey"]
    keys(ak, f"{w}: authorizedKey", *AUTHORIZED_KEY_KEYS)
    want(GUEST_PATH.fullmatch(str(ak["from"])) and GUEST_PATH.fullmatch(str(ak["to"])), w,
         "authorizedKey: from (in the dispatcher) and to (in each worker), absolute paths")
    check_key_type(ak.get("type", sshkeys.DEFAULT), w, "authorizedKey: type")
    check_key_type(doc.get("hostKeyType", sshkeys.DEFAULT), w, "hostKeyType")
    want(isinstance(ak["fromAddresses"], list) and ak["fromAddresses"]
         and all(ipv4(a) for a in ak["fromAddresses"]), w,
         "authorizedKey fromAddresses: the dispatcher slots' addresses")
    keys(doc["acl"], f"{w}: acl", *ACL_KEYS)
    want(re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+", str(doc["acl"]["user"]))
         and re.fullmatch(r"[A-Za-z0-9_-]+", str(doc["acl"]["role"])), w,
         "acl: the user (user@realm) and role whose entry on /vms/<worker> a recreate puts back")
    keys(doc["pool"], f"{w}: pool", *POOL_KEYS)
    want(GUEST_PATH.fullmatch(str(doc["pool"]["file"])) and GUEST_PATH.fullmatch(str(doc["pool"]["state"])), w,
         "pool: file (the dispatcher's worker list) and state (what it holds now), absolute paths")
    check_files(doc.get("files"), w)
    want(doc.get("launchCommand") is None or (isinstance(doc["launchCommand"], str) and doc["launchCommand"]), w,
         "launchCommand: a shell command")
    want(doc.get("rootDiskGiB") is None or is_int(doc["rootDiskGiB"], 1), w, "rootDiskGiB: a positive integer")
    pin = doc.get("pin")
    want(pin is None
         or ((distribution.image_key(str(pin)) or ("",))[0] == doc["recipe"] and str(pin).endswith(".qcow2")), w,
         f"pin: an image file of recipe {doc['recipe']}")
    check_ascii_commands(doc, w)
    want(isinstance(doc["enabled"], bool), w, "enabled must be true or false")


def check_cpu_units(doc, w):
    """A launch template's CPU weight (Proxmox's cpuunits), in the range cgroup v2 has. Left out, Proxmox's default
    (100) and no drift on it."""
    want("cpuUnits" not in doc or is_int(doc["cpuUnits"], 1, resize.CPU_UNITS_MAX), w,
         f"cpuUnits: an integer from 1 to {resize.CPU_UNITS_MAX}")


def check_key_type(t, w, what):
    """An SSH key type a template names (sshkeys.KEY_TYPES)."""
    want(isinstance(t, str) and t in sshkeys.KEY_TYPES, w, f"{what}: one of {', '.join(sshkeys.KEY_TYPES)}")


def check_host_key(hk, lxc, w):
    """A container's hostKey: one file name (an ed25519 key), or a list of one or two {name, type}, two only of
    different types and files, so a rotation can offer the old key and the new one side by side."""
    def named(n):
        return bool(FLAT_NAME.fullmatch(n)) and not n.endswith(".pub")
    want(hk is None or (lxc and (isinstance(hk, list) or named(str(hk)))), w,
         f"hostKey: an LXC launch template's, the name of its {sshkeys.DEFAULT} key in {guest.SECRETS_DIR}/ (made "
         "there at the first launch, with its .pub), or a list of one or two {name, type}")
    if not isinstance(hk, list):
        return
    want(len(hk) in (1, 2), w, "hostKey: one or two keys (two while a rotation overlaps)")
    for k in hk:
        keys(k, f"{w}: hostKey", *HOST_KEY_KEYS)
        want(isinstance(k["name"], str) and named(k["name"]), w,
             f"hostKey: name, a file in {guest.SECRETS_DIR}/ (not ending .pub)")
        check_key_type(k["type"], w, "hostKey: type")
    want(len({k["name"] for k in hk}) == len(hk) == len({k["type"] for k in hk}), w,
         "hostKey: two keys have different names and different types")


def check_health(doc, w):
    """healthCheck: `baked`, what the image alone makes true (the build's test stage runs it in
    the test instance, baked_checks, and fails the build), and `command`, what only the launch makes true; a launch
    or refresh runs both (health_command). At least one, each a shell command. `logPassing`: whether a passing
    check's last stderr line is logged (Guest.healthy), off unless set, since a check may print a secret there."""
    hc = doc["healthCheck"]
    keys(hc, f"{w}: healthCheck", (), ("baked", "command", "logPassing"))
    cmds = {k: v for k, v in hc.items() if k != "logPassing"}
    want(cmds and all(isinstance(v, str) and v.strip() for v in cmds.values()), w,
         "healthCheck: baked (what the image alone makes true: the test stage runs it too) and/or command (what the "
         "launch adds), each a shell command")
    want(isinstance(hc.get("logPassing", False), bool), w, "healthCheck logPassing: true or false")


def check_template(doc, w, built, vmids, ranges, recipes):
    """Template VMs: per node, two VMIDs used in turn, each a Proxmox template made from the image and never
    started, for something else on that node to linked-clone (a CI pool's VM slots, say; a linked clone needs its
    template on its own node's storage). So nothing that only
    a running guest uses: no MAC (each clone gets its own), no secrets, files, health check, HA or replication."""
    keys(doc, w, ("name", "recipe", "refresh", "templates", "cores", "memoryMiB", "network", "enabled"),
         ("description", "pin", "rootDiskGiB", "guestName", "cpuUnits"))
    early_launch_template(doc, w)   # nested keys first (check_all)
    check_network(doc["network"], w, ("bridge", "vlan", "address"))
    check_guest_name(doc, w)
    skip_if_unbuilt(doc["recipe"], built)
    want(doc["recipe"] in built, w, f"no pipeline builds recipe {doc['recipe']}")
    check_vm_recipe(doc, w, recipes, "a template VM is made from a VM image")
    rows = doc["templates"]
    want(isinstance(rows, list) and rows, w, "templates: one row per node, {node, vmids}")
    nodes = set()
    for r in rows:
        keys(r, f"{w}: templates", *TEMPLATE_ROW_KEYS)
        want(isinstance(r["node"], str) and config.NODE_NAME.fullmatch(r["node"]) and r["node"] not in nodes, w,
             "templates node: a node name, one row each")
        nodes.add(r["node"])
        want(isinstance(r["vmids"], list) and len(r["vmids"]) == 2
             and all(is_int(v, 100, 999999999) for v in r["vmids"]) and r["vmids"][0] != r["vmids"][1], w,
             "templates vmids: 2 VMIDs per node (a new template goes into the one not in use)")
        for v in r["vmids"]:
            want(v not in vmids, w, f"VMID {v} is also {vmids.get(v)}'s")
            want(not any(a <= v <= b for a, b in ranges), w, f"VMID {v} is in a build instance range")
            vmids[v] = doc["name"]
    want(is_int(doc["cores"], 1) and is_int(doc["memoryMiB"], 256), w, "cores ≥ 1, memoryMiB ≥ 256")
    check_cpu_units(doc, w)
    want(doc["network"]["address"] == "dhcp", w, "address: dhcp (a template is never started; each clone its own)")
    want(doc.get("rootDiskGiB") is None or is_int(doc["rootDiskGiB"], 1), w, "rootDiskGiB: a positive integer")
    pin = doc.get("pin")
    want(pin is None
         or ((distribution.image_key(str(pin)) or ("",))[0] == doc["recipe"] and str(pin).endswith(".qcow2")), w,
         f"pin: an image file of recipe {doc['recipe']}, {config.IMAGE_PREFIX}-{doc['recipe']}-<x.y.z>-<n>.qcow2")
    want(isinstance(doc["enabled"], bool), w, "enabled must be true or false")


def component_files(root, params, found):
    """{(component, version): base64 of a .tar.gz of components/<name>/<x.y.z>/} for each version that has files.
    The archive is made the same way every time (sorted, owner root, time 0), so equal files give equal bytes.
    A component directory load_dir rejected as a whole, or an entry of one it couldn't read as a document (each in
    <found>.failed), is skipped: it said why already."""
    def refuse(e):   # os.walk skips a directory it can't list: the image would be built without its files
        raise unreadable(os.path.relpath(e.filename or base, root), e)

    out = {}
    base = os.path.join(root, "components")
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not os.path.isdir(os.path.join(base, name)) or f"components/{name}" in found.failed:
            continue   # load_dir named it ("expected a directory <name>/"), and check_all carries on past it
        for v in sorted(os.listdir(os.path.join(base, name))):
            if f"components/{name}/{v}" in found.failed:   # a dangling <x.y.z>.yml, or a directory of that name
                continue
            d = os.path.join(base, name, v)
            w = f"components/{name}/{v}/"
            want(not os.path.islink(d), w, "plain files only")   # os.walk would follow it, as root on the runner
            if not os.path.isdir(d):
                continue
            want((name, v) in params, w, f"files for a version with no {v}.yml")
            raw = io.BytesIO()
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
                for dirpath, dirs, files in os.walk(d, onerror=refuse):
                    dirs.sort()
                    for sub in dirs:   # os.walk lists a link to a directory here and doesn't follow it
                        want(not os.path.islink(os.path.join(dirpath, sub)), w + sub, "plain files only")
                    for f in sorted(files):
                        full = os.path.join(dirpath, f)
                        want(os.path.isfile(full) and not os.path.islink(full), w + f, "plain files only")
                        try:
                            info = tar.gettarinfo(full, os.path.relpath(full, d))
                            want(info.isreg(), w + f, "plain files only")   # not a hard link to a file packed before
                            info.uid = info.gid = 0
                            info.uname = info.gname = "root"
                            info.mtime = 0
                            info.mode = 0o755 if info.mode & 0o100 else 0o644
                            with open(full, "rb") as fh:
                                tar.addfile(info, fh)
                        except OSError as e:
                            raise unreadable(w + os.path.relpath(full, d), e) from None
            b64 = base64.b64encode(raw.getvalue()).decode()
            want(len(b64) <= config.COMPONENT_FILES_MAX, w,
                 f"{len(b64)} bytes as base64, over {config.COMPONENT_FILES_MAX}: too many guest-agent calls to upload")
            out[(name, v)] = b64
    return out


def ipv4(a, prefix=False):
    """True if <a> is a.b.c.d (each 0-255), or with <prefix> a.b.c.d/nn (nn 0-32)."""
    octet = r"(0|[1-9][0-9]{0,2})"   # ASCII digits, no leading zero (010 isn't 10 everywhere)
    m = re.fullmatch(r"\.".join([octet] * 4) + (r"/(0|[1-9][0-9]?)" if prefix else ""), str(a))
    return bool(m) and all(int(x) <= 255 for x in m.groups()[:4]) and (not prefix or int(m.group(5)) <= 32)


# A launch template's secretRotation: what the scheduled run does when a secret changed (secretprints.rotation_check)
ROTATION_MODES = ("auto", "notify", "manual")
FLAT_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")                            # a file in SECRETS_DIR
SECRET_REF_MAX = 1024   # characters of a source entry's ref
# Under it: no .., no dot first
SECRET_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
GUEST_PATH = re.compile(r"(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+")                        # absolute; safe inside single quotes
MOUNT_POINT = re.compile(r"(/(?!\.\.?(/|$))[A-Za-z0-9_.-]+)+")                    # a dataVolume: dot-files, no . or ..
# A dataVolume never goes over the system's own files: not on or under these trees (the OS, its config, the kernel's
# and systemd's virtual filesystems), and not on these directories themselves (their subdirectories hold data, as
# /var/lib/<app> does). /srv, /opt, /home, /mnt and the rest are free.
# /var/run and /var/lock link into /run; /var/lib/{apt,dpkg,rpm,dnf,systemd} hold the image's package and init state.
SYSTEM_TREES = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/libx32", "/proc", "/run", "/sbin",
                "/sys", "/usr", "/var/lib/apt", "/var/lib/dnf", "/var/lib/dpkg", "/var/lib/rpm", "/var/lib/systemd",
                "/var/lock", "/var/run")
SYSTEM_DIRS = ("/root", "/tmp", "/var", "/var/cache", "/var/lib", "/var/log", "/var/spool", "/var/tmp")


def system_dir(path):
    """True if <path> (an absolute path, no trailing /) is a system directory a data volume mustn't hide."""
    return path in SYSTEM_DIRS or any(path == t or path.startswith(t + "/") for t in SYSTEM_TREES)
HOST_NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


def secret_source(s):
    """A launch template's secret: a name in SECRETS_DIR, {from: <path under it>, as: <name in the guest>} (a secret
    kept in a subdirectory, such as a repository's read-only deploy key), or {source: <a secrets.sources name>, ref:
    <what the source reads>, as: <name in the guest>}. Returns ("file", path under SECRETS_DIR, name in GUEST_SECRETS)
    or ("source", source, ref, name in GUEST_SECRETS), or None if it's not one: its name is always the last item."""
    if isinstance(s, str):
        return ("file", s, s) if FLAT_NAME.fullmatch(s) else None
    if not isinstance(s, dict) or not FLAT_NAME.fullmatch(str(s.get("as", ""))):
        return None
    if "source" in s:
        if set(s) != {"source", "ref", "as"} or not isinstance(s["source"], str) \
                or not config.NAME.fullmatch(s["source"]) or secret_ref_problem(s.get("ref")):
            return None
        return "source", s["source"], s["ref"], str(s["as"])
    if SECRET_PATH.fullmatch(str(s.get("from", ""))):
        return "file", str(s["from"]), str(s["as"])
    return None


def testsecret_entry(s):
    """A pipeline's testSecrets entry: a name in SECRETS_DIR, or {source, ref, as} (no {from, as} form). Returns
    secret_source's tuple, or None if it's not one."""
    entry = secret_source(s)
    return entry if entry and (entry[0] == "source" or isinstance(s, str)) else None


def check_expects_secrets(es, w):
    """A recipe version's expectsSecrets: the names of the secrets its software reads from GUEST_SECRETS, as a launch
    template's `secrets` name them there (secret_source's last item), each once; none named like a directory of code,
    which no template's secrets may be named (check_all), so it could never be supplied."""
    want(isinstance(es, list) and all(isinstance(s, str) and FLAT_NAME.fullmatch(s) for s in es), w,
         f"expectsSecrets: a list of names in {guest.GUEST_SECRETS}/ in the guest (letters, digits, _ . -), as a "
         "launch template's secrets name them")
    want(len(set(es)) == len(es), w, "expectsSecrets: each name once")
    code = [s for s in es if config.CODE_DIR.fullmatch(s)]
    want(not code, w, f"expectsSecrets: {', '.join(code)} is named like a directory of code, which no launch "
                      "template's secret may be")


def launched_version(doc, recipes, building):
    """The recipe version (its file name's x.y.z) a two-slots or same-identity launch template's guest runs: its
    pin's, else the one its recipe's pipeline builds (the newest image is that version's from its first build on).
    None if that version's file isn't in the tree (a pin to a version since deleted)."""
    pin = doc.get("pin")
    if pin:   # image_key's integers give back the file name's x.y.z: IMAGE_RE refuses leading zeros
        k = distribution.image_key(str(pin))
        v = ".".join(map(str, k[1])) if k else None
    else:
        v = building.get(doc["recipe"])
    return v if v in (recipes.get(doc["recipe"]) or {}) else None


def check_supplied_secrets(doc, w, recipes, building, failed):
    """A two-slots or same-identity launch template supplies every secret its recipe version (launched_version)
    expects (expectsSecrets): in `secrets` (any form: its name in the guest counts), or named in
    secretsSuppliedElsewhere, for one something else puts there (a launchHook, or the image's own code, say from
    its data volume: a data volume can't be mounted under /etc itself). That list names only secrets the
    recipe version expects and `secrets` doesn't supply. A recipe version not in the tree (a pin to one since
    deleted), or one that failed its own check, isn't compared, and its secretsSuppliedElsewhere isn't either."""
    opt = doc.get("secretsSuppliedElsewhere", [])
    want(isinstance(opt, list) and all(isinstance(s, str) and FLAT_NAME.fullmatch(s) for s in opt), w,
         f"secretsSuppliedElsewhere: a list of names in {guest.GUEST_SECRETS}/ in the guest (letters, digits, _ . -)")
    want(len(set(opt)) == len(opt), w, "secretsSuppliedElsewhere: each name once")
    given = {secret_source(s)[-1] for s in doc.get("secrets") or []}
    both = [s for s in opt if s in given]
    want(not both, w, f"secretsSuppliedElsewhere: {', '.join(both)} is in secrets too: name each in one of them")
    v = launched_version(doc, recipes, building)
    rw = f"recipes/{doc['recipe']}/{v}.yml"
    if v is None or rw in failed:
        return
    expected = recipes[doc["recipe"]][v].get("expectsSecrets") or []
    extra = [s for s in opt if s not in expected]
    want(not extra, w, f"secretsSuppliedElsewhere: {rw} doesn't expect {', '.join(extra)} "
                       f"(its expectsSecrets: {', '.join(expected) or 'none'})")
    missing = [s for s in expected if s not in given and s not in opt]
    want(not missing, w, f"secrets: {rw} expects {', '.join(missing)} in {guest.GUEST_SECRETS}/, which this "
                         "template's secrets don't supply: add each, or name it in secretsSuppliedElsewhere if a "
                         "launchHook, or the image's own code (from its data volume, say), puts it there")


def secret_ref_problem(ref):
    """Why <ref> can't be a source entry's ref, or None if it can: one line, at most SECRET_REF_MAX characters, no
    control characters, and never starting with - (which a wrapper that doesn't use -- could read as an option)."""
    if not isinstance(ref, str) or not ref:
        return "must be a string"
    if len(ref) > SECRET_REF_MAX:
        return f"is longer than {SECRET_REF_MAX} characters"
    if re.search(r"[\x00-\x1f\x7f-\x9f]", ref):
        return "holds a control character or a line break"
    if ref.startswith("-"):
        return "starts with -, which a command could read as an option"
    return None


def published_image_warnings(t):
    """`check`'s warnings for the loaded tree <t>, where this node's published manifests can be read (a node, as
    root; distribution.newest_manifests): each two-slots or same-identity launch template that isn't pinned, whose
    recipe's newest published image is of another version than its pipeline builds (a new version not built yet, or
    a move back to an older one) and expects a secret (its manifest's expectsSecrets) that the template neither
    supplies nor names in secretsSuppliedElsewhere: the guest runs that image until the next build. A warning, never
    a failure: the verdict depends on this node's manifests, and failing would also stop the build that ends it."""
    try:
        manifests = distribution.newest_manifests(None)
    except (OSError, AttributeError, TypeError):   # not readable here (or a manifest that isn't one): the tree alone
        return []
    building = {}   # as _check_all's (launched_version), which has passed: one pipeline per recipe
    for p in t["pipelines"].values():
        rn, _, rv = str(p.get("recipe", "")).partition("/")
        building[rn] = rv
    out = []
    for name, lt in sorted(t["launch-templates"].items()):
        if lt.get("refresh") not in ("two-slots", "same-identity") or lt.get("pin"):
            continue
        ms = [m for m in manifests.get(lt.get("recipe")) or []
              if not isinstance(m, dict) or distribution.is_published(m)]
        m = ms[0] if ms and isinstance(ms[0], dict) else {}
        k = distribution.image_key(m["file"]) if isinstance(m.get("file"), str) else None
        es = m.get("expectsSecrets")
        if not k or not isinstance(es, list) or ".".join(map(str, k[1])) == building.get(lt["recipe"]):
            continue
        given = {secret_source(s)[-1] for s in lt.get("secrets") or []} | set(lt.get("secretsSuppliedElsewhere") or [])
        missing = [s for s in es if isinstance(s, str) and s not in given]
        if missing:
            out.append(f"launch-templates/{name}.yml: {m['file']}, the newest published image of {lt['recipe']}, "
                       f"which the guest runs until the pipeline's next build, expects {', '.join(missing)} in "
                       f"{guest.GUEST_SECRETS}/, which this template doesn't supply")
    return out


def file_source_warnings(t):
    """`check`'s warnings for the loaded tree <t>: one per `file` secret source its launch templates (or pipelines'
    testSecrets) use, which is for testing only (a second copy of every credential it holds). Never a failure, and
    nothing silences it."""
    used = {}
    for name, lt in sorted(t["launch-templates"].items()):
        for s in lt.get("secrets") or []:
            src = secret_source(s)
            if src and src[0] == "source" and (config.SECRET_SOURCES.get(src[1]) or {}).get("type") == "file":
                used.setdefault(src[1], {})[name] = None   # each template once, in order
    for name, p in sorted(t["pipelines"].items()):
        for s in p.get("testSecrets") or []:
            src = testsecret_entry(s)
            if src and src[0] == "source" and (config.SECRET_SOURCES.get(src[1]) or {}).get("type") == "file":
                used.setdefault(src[1], {})[f"pipeline {name}"] = None
    return [f"secrets.sources.{src}: a file source, for testing only, used by {', '.join(names)}"
            for src, names in sorted(used.items())]


def check_files(files, w):
    """`files`: what a guest gets at launch besides its secrets, world-readable (nothing secret): a literal `content`,
    or a `knownHost` line for a host whose public key is a `from` file in SECRETS_DIR."""
    files = files or []
    want(isinstance(files, list), w, "files: a list")
    paths = set()
    for f in files:
        keys(f, f"{w}: file", *FILE_KEYS)
        want(GUEST_PATH.fullmatch(str(f["path"])) and not f"{f['path']}/".startswith(guest.GUEST_SECRETS + "/"), w,
             f"files: an absolute path (not {guest.GUEST_SECRETS} or under it: that's what secrets are for)")
        below = str(f["path"])[len(config.GUEST_CONFIG_DIR):]
        code = [x for x in below.split("/") if config.CODE_DIR.fullmatch(x)] \
            if str(f["path"]).startswith(config.GUEST_CONFIG_DIR + "/") else []
        want(not code, w, f"files: {f['path']}: {code[0] if code else ''} is named like a directory of code (bin, "
                          f"sbin, lib, lib32, lib64, libx32, libexec), which the integrity baseline never skips under "
                          f"{config.GUEST_CONFIG_DIR}: code belongs in the image")
        want(f["path"] not in paths, w, f"files: {f['path']} twice")
        paths.add(f["path"])
        if "content" in f:
            want(isinstance(f["content"], str) and "knownHost" not in f and "from" not in f, w,
                 "files: content (a string), or knownHost with from")
        else:
            want(HOST_NAME.fullmatch(str(f.get("knownHost", ""))) and FLAT_NAME.fullmatch(str(f.get("from", "")))
                 and str(f["from"]).endswith(".pub"), w,
                 f"files: knownHost (a host name) and from (a .pub file in {guest.SECRETS_DIR}/)")


def check_guest_name(doc, w):
    """guestName: the VM name before -<vmid> (default the template's name), so the console can say what a guest is
    without renaming the template (its name is also its tag, its guests.json key and its file). Proxmox's cloud-init
    makes it the guest's hostname, so it's a hostname label."""
    gn = doc.get("guestName")
    want(gn is None or (isinstance(gn, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,40}[a-z0-9]", gn)), w,
         "guestName: 2-42 lower-case letters, digits and hyphens, starting with a letter (a hostname)")


def check_name_length(doc, w, vmids):
    """A guest is named <guestName, else the template's name>-<vmid>, which is its hostname: 63 characters at most.
    Not a container launched under its own `hostname`, nor (by the caller) template VMs, which never start: Proxmox
    itself takes a longer name."""
    name = f"{doc.get('guestName') or doc['name']}-{max(vmids)}"
    want(doc.get("hostname") is not None or len(name) <= 63, w,
         f"its guest's name ({name}) would pass 63 characters: shorten the template's name, or set guestName")


RUNNER_ARG = re.compile(r"[A-Za-z0-9_/][A-Za-z0-9_=/.:-]*")   # no space, quote or $


def check_runner_keys(doc, w, lxc):
    """A persistent GitHub runner's guest: `replaces` (the guest it takes
    over from, which must be down before this one starts: they share the MAC), `githubRunner` (registered from the node
    through the App: `app` names /usr/local/lib/<app>/github-app.sh on the node, `register` the argv run as root in the
    guest with the token on its stdin) and `haRule` (the HA node-affinity rule the guest joins). Same identity only:
    one guest, one MAC, one runner name. A container may have `haRule` too, not the other two; so may a two-slots
    template (its active slot joins the rule)."""
    rp, gr, rule = doc.get("replaces"), doc.get("githubRunner"), doc.get("haRule")
    if rp is None and gr is None and rule is None:
        return
    runner = rp is not None or gr is not None
    want(doc["refresh"] == "same-identity" if runner else doc["refresh"] in ("same-identity", "two-slots"), w,
         "replaces, githubRunner: a VM's same-identity launch template only; "
         "haRule: a same-identity or two-slots one's")
    want(not (lxc and runner), w, "replaces, githubRunner: a VM's same-identity launch template only")
    want(rp is None or (re.fullmatch(r"(ct|vm):[1-9][0-9]{2,8}", str(rp))
                        and int(str(rp).split(":")[1]) not in doc["vmids"]), w,
         "replaces: ct:<vmid> or vm:<vmid>, another guest's")
    if gr is not None:
        keys(gr, f"{w}: githubRunner", *GITHUB_RUNNER_KEYS)
        want(re.fullmatch(r"[a-z][a-z0-9-]{0,40}", str(gr["app"])), w,
             "githubRunner app: a name (/usr/local/lib/<app>/github-app.sh on the node)")
        reg = gr["register"]
        want(isinstance(reg, list) and reg and all(isinstance(a, str) and RUNNER_ARG.fullmatch(a) for a in reg)
             and GUEST_PATH.fullmatch(reg[0]), w,
             "githubRunner register: an argv list, the first an absolute path, no spaces, quotes or $")
    want(rule is None or (re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", str(rule)) and doc.get("ha")), w,
         "haRule: an HA rule's name, with ha: true")


def check_volume(v, w):
    if v is not None:
        keys(v, f"{w}: dataVolume", ("sizeGiB", "mountPoint"), ("backup",))
        # It goes into the guest script's single quotes, fstab and pct's comma-separated --mp1; a dot-file
        # segment is fine (/home/app/.config/app), . and .. aren't
        want(is_int(v["sizeGiB"], 1) and MOUNT_POINT.fullmatch(str(v["mountPoint"])), w,
             "dataVolume: sizeGiB ≥ 1, mountPoint an absolute path of letters, digits and _.- (no . or .. segment)")
        want(not system_dir(str(v["mountPoint"])), w,
             f"dataVolume: mountPoint {v['mountPoint']} would hide the system's own files: not on or under "
             f"{', '.join(SYSTEM_TREES)}, nor on {', '.join(SYSTEM_DIRS)} (/srv/<name> or /var/lib/<name> is usual)")
        want(isinstance(v.get("backup", False), bool), w, "dataVolume: backup: true or false")


# What Proxmox VE takes as a bridge (PVE::JSONSchema's pve-bridge-id, pve-container's net bridge), an SDN vnet's ID
# included. Anything else would fail at a guest's creation, and a comma would add options to its net0.
BRIDGE = re.compile(r"[A-Za-z0-9_.-]+")


def check_network(n, w, required, optional=()):
    keys(n, f"{w}: network", required, optional)
    want(isinstance(n["bridge"], str) and BRIDGE.fullmatch(n["bridge"]), w,
         "network bridge: a bridge's or an SDN vnet's name (letters, digits, _ . -)")
    want(n["vlan"] is None or is_int(n["vlan"], 1, 4094), w, "network vlan: null (untagged) or 1-4094")
