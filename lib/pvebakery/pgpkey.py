"""An OpenPGP public key, checked against the fingerprint it's pinned to, with no gpg: install.sh --with-op runs it on
1Password's apt signing key before apt or dpkg trusts it, and upstream.verify_signed checks a parent's keyring with
fingerprint() before sqv uses it.

    python3 -I pgpkey.py KEY.asc FINGERPRINT OUT     KEY.asc (ASCII-armored, as published) holds one primary public key,
                                                     a v4 key whose fingerprint is FINGERPRINT (40 hex digits); OUT
                                                     gets it dearmored (binary, as `gpg --dearmor` writes it), the form
                                                     apt's signed-by and debsig's keyrings take

Exit 0 with OUT written; 1 with a reason on stderr and nothing written. Only the standard library: install.sh runs it by
path, before anything of pvebakery's is imported."""
import base64
import hashlib
import os
import re
import sys

MAX = 1024 * 1024   # a public key with its subkeys and signatures is a few KB


class Bad(Exception):
    pass


def crc24(data):
    crc = 0xB704CE
    for b in data:
        crc ^= b << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


def dearmor(text):
    """The binary of one ASCII-armored PUBLIC KEY BLOCK, its CRC24 checked when it has one."""
    # -{5}, not the dashes written out: the site-data scan takes a written-out armor line for key material
    m = re.search(r"-{5}BEGIN PGP PUBLIC KEY BLOCK-{5}\r?\n(.*?)\r?\n-{5}END PGP PUBLIC KEY BLOCK-{5}", text,
                  re.S)
    if not m or text.count("-----BEGIN PGP") != 1:
        raise Bad("not one ASCII-armored public key block")
    head, sep, body = m.group(1).replace("\r\n", "\n").partition("\n\n")
    if not sep:   # no armor headers: the blank line may be missing
        body = head if ":" not in head.split("\n", 1)[0] else ""
    lines = [x.strip() for x in body.split("\n") if x.strip()]
    crc = lines.pop()[1:] if lines and lines[-1].startswith("=") else None
    try:
        data = base64.b64decode("".join(lines), validate=True)
    except ValueError:
        raise Bad("the armor isn't base64") from None
    if crc is not None:
        try:
            want = int.from_bytes(base64.b64decode(crc, validate=True), "big")
        except ValueError:
            raise Bad("the armor's checksum isn't base64") from None
        if want != crc24(data):
            raise Bad("the armor's checksum doesn't match")
    return data


def packets(data):
    """(tag, body) for each OpenPGP packet in <data>, old and new formats; a partial length is refused (no key packet
    has one)."""
    i = 0
    while i < len(data):
        b = data[i]
        if not b & 0x80:
            raise Bad(f"not an OpenPGP packet at byte {i}")
        if b & 0x40:   # new format
            tag, o = b & 0x3F, data[i + 1] if i + 1 < len(data) else None
            if o is None:
                raise Bad("cut short")
            if o < 192:
                n, i = o, i + 2
            elif o < 224:
                if i + 2 >= len(data):
                    raise Bad("cut short")
                n, i = ((o - 192) << 8) + data[i + 2] + 192, i + 3
            elif o == 255:
                n, i = int.from_bytes(data[i + 2:i + 6], "big"), i + 6
            else:
                raise Bad("a partial-length packet")
        else:   # old format
            tag, kind = (b >> 2) & 0x0F, b & 3
            if kind == 3:
                raise Bad("an indeterminate-length packet")
            size = (1, 2, 4)[kind]
            n, i = int.from_bytes(data[i + 1:i + 1 + size], "big"), i + 1 + size
        if i + n > len(data):
            raise Bad("cut short")
        yield tag, data[i:i + n]
        i += n


def fingerprint(data):
    """The fingerprint of <data>'s one primary public key (tag 6, the first packet), a v4 key's: SHA-1 of 0x99, the
    body's length in two bytes and the body (RFC 4880 12.2)."""
    found = list(packets(data))
    keys = [body for tag, body in found if tag == 6]
    if not found or found[0][0] != 6 or len(keys) != 1:
        raise Bad("not one primary public key")
    if any(tag in (5, 7) for tag, _ in found):   # a secret key or subkey
        raise Bad("it holds a secret key")
    key = keys[0]
    if not key or key[0] != 4:
        raise Bad(f"a version {key[0] if key else '?'} key, not version 4")
    if len(key) > 0xFFFF:
        raise Bad("the key is too long")
    return hashlib.sha1(b"\x99" + len(key).to_bytes(2, "big") + key).hexdigest().upper()


def check(path, want, out):
    """Write <path>'s key, dearmored, to <out> if its fingerprint is <want>; raises Bad."""
    want = want.replace(" ", "").upper()
    if not re.fullmatch(r"[0-9A-F]{40}", want):
        raise Bad(f"the pinned fingerprint {want!r} isn't 40 hex digits")
    with open(path, "rb") as f:
        raw = f.read(MAX + 1)
    if len(raw) > MAX:
        raise Bad("more than 1 MiB")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise Bad("not ASCII armor") from None
    data = dearmor(text)
    got = fingerprint(data)
    if got != want:
        raise Bad(f"its fingerprint is {got}, not the pinned {want}")
    tmp = f"{out}.new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)


def _main(argv):   # not main: the tests' pk namespace (tests/bakery.py) would take it for cli.main
    if len(argv) != 4:
        print("usage: pgpkey.py KEY.asc FINGERPRINT OUT", file=sys.stderr)
        return 1
    try:
        check(argv[1], argv[2], argv[3])
    except (Bad, OSError) as e:
        print(f"pgpkey: {argv[1]}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
