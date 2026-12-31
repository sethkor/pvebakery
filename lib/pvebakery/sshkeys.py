"""pvebakery.sshkeys: the SSH key types a launch template can name: a container's host keys (hostKey), a key read back
from a guest (readBack), a warm pool's host and dispatcher keys.

Each type's algorithm name, ssh-keygen arguments, file name and public key layout are OpenSSH's own (its 10.7
sshkey.c, ssh-keygen.c, pathnames.h, ssh-mldsa-eddsa.c and ssh-mldsa-ecdsa.c). Where a template names no type it's
DEFAULT, which is what every template meant before there was a choice.
"""
import base64
import collections
import struct

SSH_DIR = "/etc/ssh"
DEFAULT = "ed25519"


def _s(b):
    """An SSH string: its length, then its bytes."""
    return struct.pack(">I", len(b)) + b


def _len(n):
    return struct.pack(">I", n)


# algorithm  the key's name on the wire and in a .pub or known_hosts line
# keygen     ssh-keygen's arguments for one
# file       sshd's own name for such a host key, in SSH_DIR
# since      the first OpenSSH release with it, for a message (None: every one a supported parent has)
# layout     the public key blob: bytes that must be there as they are, and counts of bytes that may be anything. A
#            P-384 point is uncompressed (0x04, then two 48-byte coordinates), the only form OpenSSH takes
KeyType = collections.namedtuple("KeyType", "algorithm keygen file since layout")
_P384 = 1 + 2 * 48
_MLDSA44, _MLDSA87 = 1312, 2592   # an ML-DSA public key's bytes (FIPS 204)
KEY_TYPES = {
    "ed25519": KeyType("ssh-ed25519", ("-t", "ed25519"), "ssh_host_ed25519_key", None,
                       (_s(b"ssh-ed25519") + _len(32), 32)),
    "ecdsa-p384": KeyType("ecdsa-sha2-nistp384", ("-t", "ecdsa", "-b", "384"), "ssh_host_ecdsa_key", None,
                          (_s(b"ecdsa-sha2-nistp384") + _s(b"nistp384") + _len(_P384) + b"\x04", _P384 - 1)),
    "mldsa44-ed25519": KeyType("ssh-mldsa44-ed25519", ("-t", "mldsa44-ed25519"), "ssh_host_mldsa44_ed25519_key",
                               "10.6", (_s(b"ssh-mldsa44-ed25519") + _len(_MLDSA44 + 32), _MLDSA44 + 32)),
    "mldsa87-p384": KeyType("ssh-mldsa87-p384", ("-t", "mldsa87-p384"), "ssh_host_mldsa87_p384_key", "10.7",
                            (_s(b"ssh-mldsa87-p384") + _len(_MLDSA87 + 4 + _P384), _MLDSA87,
                             _len(_P384) + b"\x04", _P384 - 1)),
}
# Every host key file sshd, Proxmox's create or `ssh-keygen -A` may have made
HOST_KEY_FILES = ("ssh_host_rsa_key", "ssh_host_ecdsa_key", "ssh_host_dsa_key", "ssh_host_ed25519_key",
                  "ssh_host_mldsa44_ed25519_key", "ssh_host_mldsa87_p384_key")


def fits(blob, layout):
    """Whether <blob> is exactly <layout>: nothing missing, nothing after it."""
    at = 0
    for part in layout:
        if isinstance(part, bytes):
            if blob[at:at + len(part)] != part:
                return False
            at += len(part)
        else:
            at += part
    return at == len(blob)


def parse(text, types):
    """`<algorithm> <base64>` from one line of text holding one public key of one of <types>, or None for anything
    else: more lines, options before the key, another type, a blob that isn't exactly that type's."""
    lines = [x for x in str(text).splitlines() if x.strip()]
    parts = lines[0].split() if len(lines) == 1 else []
    if len(parts) < 2:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    for t in types:
        k = KEY_TYPES[t]
        if parts[0] == k.algorithm and fits(blob, k.layout):
            return f"{k.algorithm} {base64.b64encode(blob).decode()}"
    return None


def host_keys(lt):
    """A launch template's hostKey as [(file name in SECRETS_DIR, type)]: a name alone is one DEFAULT key."""
    hk = lt.get("hostKey")
    if not hk:
        return []
    return [(hk, DEFAULT)] if not isinstance(hk, list) else [(k["name"], k["type"]) for k in hk]


def other_files(types):
    """The host key files (and their .pub) that aren't of <types>."""
    ours = {KEY_TYPES[t].file for t in types}
    return tuple(f + x for f in HOST_KEY_FILES if f not in ours for x in ("", ".pub"))


def sshd_conf(types):
    """The sshd drop-in's text that makes the host keys of <types> the only ones sshd offers."""
    return "".join(f"HostKey {SSH_DIR}/{KEY_TYPES[t].file}\n" for t in types)


def needs(t):
    """What a message adds about a type: the OpenSSH release it needs, or nothing for one every release has."""
    return f" (it needs OpenSSH {KEY_TYPES[t].since} or later)" if KEY_TYPES[t].since else ""


def make_script(t):
    """Shell, in SSH_DIR in a guest: a new host key of type <t>, in place of any under its name."""
    k = KEY_TYPES[t]
    return f"rm -f {k.file} {k.file}.pub\nssh-keygen -q {' '.join(k.keygen)} -N '' -f {k.file}\n"


def offered_script(types, only):
    """Shell that fails unless the guest's OpenSSH reads each host key of <types> and its sshd's config offers them:
    its HostKey files are exactly those, in that order (<only>), or have those among them, and its HostKeyAlgorithms
    has each type's. sshd starts without a key it can't load and only logs it, so a guest that is up doesn't show it.
    `sshd -T` prints its keywords in lower case or as in the manual (hostkey, HostKey), by release."""
    files = [f"{SSH_DIR}/{KEY_TYPES[t].file}" for t in types]
    out = "".join(f"ssh-keygen -yf {f} >/dev/null\n" for f in files)
    out += ("mkdir -p /run/sshd\n"   # sshd -T refuses without it, and it's there only while Debian's sshd runs
            "conf=$(/usr/sbin/sshd -T)\n"
            "have=\" $(printf '%s\\n' \"$conf\" | sed -n 's/^[Hh]ost[Kk]ey //p' | tr '\\n' ' ')\"\n"
            "algs=\",$(printf '%s\\n' \"$conf\" | sed -n 's/^[Hh]ost[Kk]ey[Aa]lgorithms //p'),\"\n")
    for want in [" ".join(files)] if only else files:
        test = f'[ "$have" = " {want} " ]' if only else f'case "$have" in *" {want} "*) true ;; *) false ;; esac'
        out += f"{test} || {{ echo \"sshd's host keys are$have, not {want}\" >&2; exit 1; }}\n"
    for t in types:
        alg = KEY_TYPES[t].algorithm
        out += (f'case "$algs" in *",{alg},"*) ;; *) echo "sshd\'s HostKeyAlgorithms has no {alg}" >&2; exit 1 ;; '
                "esac\n")
    return out
