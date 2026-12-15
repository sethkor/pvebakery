#!/usr/bin/python3 -I
"""Check a 1Password source's setup from a node, as root (docs/secret-sources.md): the op CLI, which vaults the
service account's token can read, its rate limits, an item's fields with their refs by ID, and how big each ref's
value is. It never prints the token or a value. op runs with a throwaway config directory, removed again, so nothing
is left in root's home. It reads the token and runs op as pvebakery-op does, so it works before the source is in
pvebakery.yaml; once it is, `pvebakery secret-source test` checks a ref through pvebakery itself.

    pvebakery-op-check [--item <name or ID> --vault <name or ID>] [op://<vault>/<item>/<field> ...]

Settings, as pvebakery-op's: PVEBAKERY_OP_TOKEN_FILE (default /etc/pve/priv/pvebakery/sources/op-token) and
PVEBAKERY_OP_CLI (default op, on PATH). Exit 0 when every step worked; 1 when one didn't, or a value is empty or
over pvebakery's 60 KiB cap; 2 for a usage error. A token that reads more than one vault is a warning, not a
failure: it may be meant, but every item in each of them is readable by root on any node."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

TOKEN_FILE = os.environ.get("PVEBAKERY_OP_TOKEN_FILE", "/etc/pve/priv/pvebakery/sources/op-token")
OP = os.environ.get("PVEBAKERY_OP_CLI", "op")
VALUE_MAX = 60 * 1024   # pvebakery's cap on a source's value (secretsrc.SECRET_VALUE_MAX)
TIMEOUT = 60
# op says this on stderr whenever OP_CONFIG_DIR is set: the throwaway directory, not a problem
QUIET = "Using configuration at non-standard location"


class Op:
    """op with the token in its environment only and a config directory of its own. Every other OP_* variable in
    the caller's environment is left out (OP_CONNECT_HOST, OP_ACCOUNT, a session's token), so op signs in with this
    token alone, as it does under pvebakery, whose sources run in a fixed environment."""

    def __init__(self, token, config):
        env = {k: v for k, v in os.environ.items() if not k.startswith("OP_")}
        self.env = dict(env, HOME=config, OP_CONFIG_DIR=config, OP_SERVICE_ACCOUNT_TOKEN=token)

    def run(self, *args):
        """(exit status, stdout as bytes, stderr's lines but op's config notice); never raises for op's failures."""
        try:
            p = subprocess.run([OP, *args], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=TIMEOUT, check=False)
        except FileNotFoundError:
            return 127, b"", [f"{OP}: not found (install op, or set PVEBAKERY_OP_CLI)"]
        except subprocess.TimeoutExpired:
            return 124, b"", [f"op {args[0]}: no answer in {TIMEOUT} s"]
        err = [line for line in p.stderr.decode(errors="replace").splitlines() if line.strip() and QUIET not in line]
        return p.returncode, p.stdout, err


def read_token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            token = f.read().rstrip("\n")   # as pvebakery-op.sh's $(cat): only trailing newlines
    except OSError as e:
        sys.exit(f"can't read the token file {TOKEN_FILE}: {e.strerror} (run as root; docs/secret-sources.md says "
                 "how to put it there)")
    if not token:
        sys.exit(f"the token file {TOKEN_FILE} is empty")
    return token


def fail(what, err):
    print(f"FAIL  {what}" + "".join(f"\n        {line}" for line in err))
    return False


def check_cli(op):
    rc, out, err = op.run("--version")
    if rc != 0:
        return fail("op --version", err)
    print(f"ok    op {out.decode().strip()}")
    return True


def check_vaults(op):
    rc, out, err = op.run("vault", "list", "--format", "json")
    if rc != 0:
        return fail("the token can't list its vaults (a wrong or revoked token?)", err)
    vaults = json.loads(out or b"[]")
    names = ", ".join(f"{v.get('name')} ({v.get('id')})" for v in vaults)
    if len(vaults) == 1:
        print(f"ok    the token reads one vault: {names}")
    elif not vaults:
        return fail("the token reads no vault: grant the service account read access to the guests' vault", [])
    else:
        print(f"WARN  the token reads {len(vaults)} vaults: {names}. Every item in each of them is readable by root"
              " on any node; pvebakery needs only the guests' vault")
    return True


def check_limits(op):
    rc, out, err = op.run("service-account", "ratelimit")
    if rc != 0:
        return fail("op service-account ratelimit", err)
    print("ok    rate limits (the account's is shared by every service account on it):")
    for line in out.decode().splitlines():
        print(f"        {line}")
    return True


def check_item(op, item, vault):
    rc, out, err = op.run("item", "get", item, "--vault", vault, "--format", "json")
    if rc != 0:
        return fail(f"item {item} in vault {vault}", err)
    got = json.loads(out)
    vault_id = (got.get("vault") or {}).get("id", vault)
    print(f"ok    item {got.get('title')} ({got.get('id')}) in vault {vault_id}: its fields, and each one's ref by ID "
          "(one request a read; by names, about three):")
    for f in got.get("fields", []):   # never f["value"]
        print(f"        {f.get('label')}  {f.get('type')}  op://{vault_id}/{got.get('id')}/{f.get('id')}")
    return True


def check_ref(op, ref):
    rc, out, err = op.run("--cache=false", "read", "--no-newline", "--", ref)
    if rc != 0:
        return fail(ref, err)
    size, notes = len(out), []
    try:
        out.decode("utf-8")
        notes.append("UTF-8")
    except UnicodeDecodeError:
        notes.append("not UTF-8")
    if out.endswith(b"\n"):
        notes.append("ends in a newline, which the guest gets too")
    del out
    if size == 0:
        return fail(f"{ref}: an empty value", [])
    if size > VALUE_MAX:
        return fail(f"{ref}: {size} bytes, over pvebakery's {VALUE_MAX}-byte cap", [])
    print(f"ok    {ref}: {size} bytes, {', '.join(notes)}, not shown")
    return True


def main(argv):
    ap = argparse.ArgumentParser(prog="pvebakery-op-check", description=__doc__.split("\n\n")[0])
    ap.add_argument("--item", help="list this item's fields and their refs by ID (with --vault)")
    ap.add_argument("--vault", help="the item's vault")
    ap.add_argument("refs", nargs="*", metavar="op://<vault>/<item>/<field>")
    a = ap.parse_args(argv)
    if bool(a.item) != bool(a.vault):
        ap.error("--item and --vault go together")
    token = read_token()
    config = tempfile.mkdtemp(prefix="pvebakery-op-check.")
    try:
        op = Op(token, config)
        ok = check_cli(op) and check_vaults(op)
        if ok:
            ok = check_limits(op)
            if a.item:
                ok = check_item(op, a.item, a.vault) and ok
            for ref in a.refs:
                ok = check_ref(op, ref) and ok
    finally:
        shutil.rmtree(config, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
