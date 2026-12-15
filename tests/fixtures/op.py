#!/usr/bin/python3 -I
"""A stand-in for 1Password's op CLI, for examples/secret-sources/pvebakery-op.sh's tests (test_secret_wrappers.py):
only `op --cache=false read --no-newline -- op://<vault>/<item>/<field>`, the way the wrapper calls it. It refuses
any other call (exit 2), and one without the service account's token; the item picks what happens:

    web        its fields password and username          missing    not found, as op says it
    busy       rate-limited                              offline    no such host
    hang       never answers                             huge       70 KiB
    trailing   a value that ends in a newline           bare-…     not found, naming the ref without quotes
    flaky      timed out, between two contractions      sq-…       not found, the item in single quotes alone

The values are the test's (test_secret_wrappers.VALUE and USERNAME), and the token TOKEN."""
import os
import sys
import time

VALUE = "correct-horse-battery-staple"
USERNAME = "web-admin"
TOKEN = "example-service-account-token"


def error(text):
    print(f"[ERROR] 2026/12/15 10:00:00 {text}", file=sys.stderr)
    return 1


def main(args):
    if args[:4] != ["--cache=false", "read", "--no-newline", "--"] or len(args) != 5:
        print(f"op stub: an unexpected call: {args}", file=sys.stderr)
        return 2
    if os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") != TOKEN:
        return error("authorization prompt dismissed, please try again")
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
