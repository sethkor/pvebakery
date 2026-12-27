"""pvebakery.owner: which build made a build or test instance, or a staging directory, written on the thing itself, so a
clean-up never takes a running build's for what a cut-off one left (cleanup.py).

The token is "<node> <boot id> <pid> <start time> <started>": the node that runs the build, its process
(waiting.queue_proc) and when the build began, in milliseconds. An instance has it in its note, on a line of its own
(OWNER_LINE); a staging directory is named after it. A directory has its name from the start. An instance doesn't:
while Proxmox imports its disks its config has `lock: create` and Proxmox's own `meta` line, and tags, name and note
come in one go after that. So one with our tag has its note too, and a create that was cut off leaves a guest with
neither, which no clean-up touches (instance.half_made).
"""
import re

OWNER_LINE = "pvebakery-owner:"   # not from the site config: a changed naming key mustn't hide who made an instance
RUN_DIR = "run_"   # a staging directory's name: this, then the token with _ for its spaces (a node's name has none)
UNREADABLE_OWNER = "unreadable"   # what owner_in_note and owner_of_dir say of an owner that's there but can't be read
_OWNER = re.compile(r"([A-Za-z0-9][A-Za-z0-9.-]*) ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12} [0-9]+ [0-9]+) ([0-9]+)")


def owner_token(node, proc, started):
    """The token of the build that process <proc> (waiting.queue_proc) of <node> began at <started> (time.time())."""
    return f"{node} {proc} {int(started * 1000)}"


def owner_entry(made_by):
    """Owner token <made_by> as jobs.verdict takes a job: {node, proc, started}. None if it isn't one."""
    m = _OWNER.fullmatch(made_by or "")
    return {"node": m[1], "proc": m[2], "started": int(m[3]) / 1000} if m else None


def owner_note(made_by):
    return f"{OWNER_LINE} {made_by}"


def owner_in_note(description):
    """The owner token in an instance's note: None with no owner line, UNREADABLE_OWNER for one that isn't whole, or
    for more than one."""
    text = str(description or "")
    if OWNER_LINE not in text:
        return None
    lines = [x.strip() for x in text.splitlines() if OWNER_LINE in x]
    got = lines[0].removeprefix(OWNER_LINE).strip() if len(lines) == 1 else ""
    return got if owner_entry(got) else UNREADABLE_OWNER


def owner_dir(made_by):
    """The name of build <made_by>'s staging directory."""
    return RUN_DIR + made_by.replace(" ", "_")


def owner_of_dir(name):
    """The owner token in the staging entry <name>: None for one no build with an owner makes, UNREADABLE_OWNER for one
    named like it that isn't whole."""
    if not name.startswith(RUN_DIR):
        return None
    got = name.removeprefix(RUN_DIR).replace("_", " ")
    return got if owner_entry(got) else UNREADABLE_OWNER


def why_kept(got, mine, state, strangers):
    """Why the thing with owner <got> (owner_in_note, owner_of_dir) isn't a leftover, or None when it's one, and may be
    destroyed. <mine>: this build's token; <state>: what's known of the owner's process ("live", "dead", "unknown");
    <strangers>: a job runs, or may, that writes no owner (one of an older pvebakery). Only a dead owner makes a
    leftover, or no owner when no job could have made it: anything in doubt is kept."""
    if got is None:
        return "it has no owner, and a job of an older pvebakery may still run" if strangers else None
    if got == mine:
        return "it's this build's"
    if got == UNREADABLE_OWNER:
        return "its owner can't be read; if no build runs, destroy it by hand"
    if state == "dead":
        return None
    return ("its build still runs" if state == "live" else
            f"{got.split()[0]} can't say whether its build still runs; if it doesn't, destroy it by hand")
