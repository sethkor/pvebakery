#!/usr/bin/python3 -I
"""A stand-in for 1Password's op CLI, for the tests of examples/secret-sources/pvebakery-op.sh and
pvebakery-op-check.py (test_secret_wrappers.py): `op --cache=false read --no-newline -- op://<vault>/<item>/<field>`,
the way the wrapper calls it, and for the check also `--version`, `vault list --format json` (STUB_OP_VAULTS vaults,
default 1), `service-account ratelimit` and `item get web --vault <v> --format json`. Each call appends its config
directory (OP_CONFIG_DIR) to STUB_OP_LOG when that's set. It refuses any other call (exit 2), and one without the
service account's token; the item picks what happens to a read:

    web        its fields password and username          missing    not found, as op says it
    busy       rate-limited                              offline    no such host
    hang       never answers                             huge       70 KiB
    trailing   a value that ends in a newline           bare-…     not found, naming the ref without quotes
    flaky      timed out, between two contractions      sq-…       not found, the item in single quotes alone

The values are the test's (test_secret_wrappers.VALUE and USERNAME), and the token TOKEN."""
import json
import os
import sys
import time

VALUE = "correct-horse-battery-staple"
USERNAME = "web-admin"
TOKEN = "example-service-account-token"


def error(text):
    print(f"[ERROR] 2026/12/15 10:00:00 {text}", file=sys.stderr)
    return 1


def other(args):
    """The calls pvebakery-op-check makes besides read; None for one it doesn't."""
    if args == ["--version"]:
        print("2.42.0")
    elif args == ["vault", "list", "--format", "json"]:
        n = int(os.environ.get("STUB_OP_VAULTS", "1"))
        print(json.dumps([{"id": f"vaultid{i}", "name": f"example-vault{i or ''}"} for i in range(n)]))
    elif args == ["service-account", "ratelimit"]:
        print("TYPE       ACTION        LIMIT    USED    REMAINING    RESET")
        print("account    read_write    1000     41      959          11 hours from now")
    elif args[:3] == ["item", "get", "web"] and args[3:] == ["--vault", "example-vault", "--format", "json"]:
        print(json.dumps({"id": "itemid", "title": "web", "vault": {"id": "vaultid0", "name": "example-vault"},
                          "fields": [{"id": "password", "label": "password", "type": "CONCEALED", "value": VALUE},
                                     {"id": "fieldid", "label": "username", "type": "STRING", "value": USERNAME}]}))
    elif args[:2] == ["item", "get"]:
        return error(f"\"{args[2]}\" isn't an item in the \"{args[4]}\" vault.")
    else:
        return None
    return 0


def main(args):
    if any(k.startswith("OP_CONNECT") or k == "OP_ACCOUNT" for k in os.environ):
        return error("signed in some other way: OP_CONNECT_* or OP_ACCOUNT reached op")
    if os.environ.get("STUB_OP_LOG"):
        with open(os.environ["STUB_OP_LOG"], "a", encoding="utf-8") as f:
            f.write(os.environ.get("OP_CONFIG_DIR", "-") + "\n")
    if args[:1] != ["--version"] and os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") != TOKEN:
        return error("authorization prompt dismissed, please try again")
    rc = other(args)
    if rc is not None:
        return rc
    if args[:4] != ["--cache=false", "read", "--no-newline", "--"] or len(args) != 5:
        print(f"op stub: an unexpected call: {args}", file=sys.stderr)
        return 2
    parts = args[4].removeprefix("op://").split("/")
    if not args[4].startswith("op://") or len(parts) != 3:
        return error(f"could not parse secret reference: {args[4]}")
    vault, item, field = parts
    if item == "web" and field in ("password", "username"):
        sys.stdout.write(VALUE if field == "password" else USERNAME)
    elif item == "trailing":
        sys.stdout.write(VALUE + "\n")
    elif item == "huge":
        sys.stdout.write("x" * 70 * 1024)
    elif item == "busy":
        return error("Too many requests. Your client has been rate-limited. Try again in 52 seconds")
    elif item == "offline":
        return error('Get "https://my.1password.com/api/v1/vaults": dial tcp: lookup my.1password.com: no such host')
    elif item == "flaky":
        return error("couldn't read item: request timed out, op isn't reachable")
    elif item.startswith("sq-"):
        return error(f"'{item}' isn't an item in this vault")
    elif item.startswith("bare-"):
        return error(f"could not read secret {args[4]}: no item matched")
    elif item == "hang":
        time.sleep(3600)
    else:
        return error(f"could not read secret '{args[4]}': \"{item}\" isn't an item in the \"{vault}\" vault. "
                     "Specify the item with its UUID or name.")
    return 0


sys.exit(main(sys.argv[1:]))
