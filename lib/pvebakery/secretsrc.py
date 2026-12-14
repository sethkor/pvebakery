"""pvebakery.secretsrc: a launch template's secrets, read once per launch or refresh, before anything about its guest
changes.

read_secrets() reads every entry of a template's `secrets` (a name in secrets.dir, or {from, as}) into {name in the
guest: value}. launch.refresh, launch_ct and refresh_ct call it on each path just before its first change to a guest
(a two-slots slot's retire or destroy, a same-identity VM's create or swap marker, a container's create or swap
marker), after any return that changes nothing, and hand the values to the guest object (Guest.values), whose
push_secrets and push_identity write them. So a secret that can't be read fails the launch or refresh with the guest
that runs now untouched, rather than after its stop. (Not `resolve`: the tests patch every module's `resolve`.)

Values are only ever held in memory: never written to disk on the node, logged or put into an error. An error names
the secret, never its content or an exception's text.

A name used from another of pvebakery's modules is read as that module's attribute (guest.SECRETS_DIR) at each call,
which is where tests patch it.
"""
import os

from pvebakery import guest, instance, schema


def read_secrets(lt, log):
    """{name in the guest: value} for each of <lt>'s `secrets`, read now. Raises BuildFailed("refresh", "secrets")
    naming the first one that can't be read (missing, unreadable, not UTF-8), before anything has changed."""
    values = {}
    for s in lt.get("secrets") or []:
        src, name = schema.secret_source(s)
        path = os.path.join(guest.SECRETS_DIR, src)
        try:
            with open(path, encoding="utf-8") as f:
                values[name] = f.read()
        except (OSError, UnicodeDecodeError) as e:   # the type only: a decode error's text quotes the bytes it met
            raise instance.BuildFailed("refresh", "secrets", f"{lt['name']}: secret {name}: {path} not read "
                                       f"({type(e).__name__}); nothing changed") from None
    if values:
        log.line(f"{lt['name']}: {len(values)} secret{'s' if len(values) != 1 else ''} read")
    return values
