"""pvebakery.upstream: the dependency sources a recipe resolves (the parent images, built in; packages and releases,
pvebakery.yaml's `sources`), fetched and parsed: resolve().

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import functools
import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from pvebakery import config, integrity, parentdefs, pgpkey, pve


# ---- dependency sources ----------------------------------------------------------------------------------

# Bytes fetch_raw takes of one response, which the root runner holds in memory. The biggest built-in one is an APKINDEX
# (2.5 MB, checked 2026-12-27); a site's `apt` source may name a whole archive's uncompressed Packages, tens of MB.
FETCH_MAX = 256 << 20


class HttpsStays(urllib.request.HTTPRedirectHandler):
    """Follows redirects as urllib does, but never from https to anything else: the sources that rest on HTTPS alone
    (docs/threat-model.md) would then rest on nothing. Refused as the HTTPError of the redirect itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = urllib.parse.urlsplit(newurl).scheme.lower()
        if req.type == "https" and scheme != "https":
            raise urllib.error.HTTPError(req.full_url, code, f"redirect from https to {scheme} refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(HttpsStays)


def check_whole(r, size, what):
    """ConnectionError if <size>, the bytes read of response <r> to its end, is less than its Content-Length:
    http.client says so itself only for a read() with no size. A response that gives no length can't be checked."""
    want = r.headers.get("Content-Length") or ""
    if re.fullmatch(r"[0-9]{1,18}", want) and size < int(want):
        raise ConnectionError(f"{what} cut short: {size} of {want} bytes")


def fetch_raw(url):
    """<url>'s body, as bytes: what a signature is checked over. ValueError over FETCH_MAX bytes; a body cut short is a
    ConnectionError, an outage."""
    with open_stream(url) as r:
        try:
            data = r.read(FETCH_MAX + 1)
        except http.client.IncompleteRead as e:   # a chunked body
            raise ConnectionError(f"{url} cut short ({e})") from None
        if len(data) > FETCH_MAX:
            raise ValueError(f"{url} is over {FETCH_MAX} bytes")
        check_whole(r, len(data), url)
    return data


def fetch(url):
    return fetch_raw(url).decode("utf-8", "replace")


def open_stream(url):
    """<url>'s response, to read in parts: a file too big to hold in memory (verify_signed_image's image). An https
    <url> is never redirected off https (HttpsStays)."""
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    return _opener.open(req, timeout=config.TIMEOUT)


SQV = "/usr/bin/sqv"   # Sequoia's signature verifier: apt's and pveam's on Proxmox VE 9 (pve-manager depends on it)


class Unverified(ValueError):
    """A parent's signed checksum file (or signed image) that doesn't verify by its pinned key (a bad or missing
    signature, another key's, its keyring wrong, sqv missing or failing; an image that isn't its checksum file's):
    may be tampering, so the daily run warns at once, not after warn.source_down_days as for a source it can't reach.
    A ValueError, so every caller still fails closed."""


def signature_refused(e):
    """HTTPError <e>, for a signature whose checksum file or image is there, isn't an outage: any client error but the
    ones that mean "later" (408, 425 and 429). A server error may be one, so it warns only after
    warn.source_down_days."""
    return 400 <= e.code < 500 and e.code not in (408, 425, 429)


def pinned_keyring(p):
    """The path of parent <p>'s keyring, once it's checked to hold p.signer's key alone; raises Unverified if not."""
    keyring = os.path.join(parentdefs.KEYS, p.keyring)
    try:
        with open(keyring, "rb") as f:
            raw = f.read(pgpkey.MAX + 1)
        if len(raw) > pgpkey.MAX:
            raise pgpkey.Bad("more than 1 MiB")
        got = pgpkey.fingerprint(raw)
    except (OSError, pgpkey.Bad) as e:
        raise Unverified(f"parent {p.name}: keyring {p.keyring}: {e}") from None
    if got != p.signer:
        raise Unverified(f"parent {p.name}: keyring {p.keyring} holds {got}, not the pinned {p.signer}")
    return keyring


def sqv_check(p, keyring, sig_path, data_path, what):
    """sqv: the detached signature at <sig_path> over the file at <data_path> (<what>, for the message: the signature
    and the file it's over), by <keyring>; raises Unverified unless it verifies and sqv names p.signer as the key that
    signed (not only exit 0)."""
    try:
        r = subprocess.run([SQV, "--keyring", keyring, sig_path, data_path], capture_output=True,
                           text=True, errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unverified(f"parent {p.name}: sqv didn't run ({type(e).__name__}: {e})") from None
    if r.returncode != 0:
        detail = " ".join((r.stderr or r.stdout).split())[-300:]
        raise Unverified(f"parent {p.name}: {what} (sqv exit {r.returncode}: {detail})")
    signers = {line.strip().upper() for line in r.stdout.splitlines() if line.strip()}
    if p.signer not in signers:
        raise Unverified(f"parent {p.name}: sqv names {sorted(signers)} as the signer, not the pinned {p.signer}")


def verify_signed(p, data, sig):
    """Check <sig> (bytes: an OpenPGP detached signature, armored or binary) over <data> (bytes: parent <p>'s
    checksum file) with sqv, against p.keyring, which must hold p.signer's key alone; raises
    Unverified if it doesn't verify, and sqv must name p.signer as the key that signed (not only exit 0)."""
    keyring = pinned_keyring(p)
    with tempfile.TemporaryDirectory(prefix="pvebakery-sums-") as d:
        paths = {n: os.path.join(d, n) for n in ("sums", "sig")}
        for n, b in (("sums", data), ("sig", sig)):
            with open(paths[n], "wb") as f:
                f.write(b)
        sqv_check(p, keyring, paths["sig"], paths["sums"], f"{p.signature} doesn't verify {p.sums}")


IMAGE_MAX = 8 << 30   # bytes verify_signed_image fetches of an image at most (Alpine's 3.25 qcow2: 172 MB)
CHUNK = 1 << 20
_verified = set()   # (parent, url, digest) verify_signed_image has passed in this process: each once, for every node
_refused = {}   # (parent, url, digest) -> why it was refused in this process: not fetched again for each node


def verify_signed_image(p, src, timeout, workdir):
    """For a parent whose signature is over the image itself (p.signs "image": Alpine's), check build <src> (as
    resolve_parent returns it) before any node downloads it: fetch the image from src["url"] into a temporary file
    under <workdir>, within <timeout> seconds, and check that it hashes to the digest its checksum file gave
    (src[p.checksum], which the node's download is then checked against) and that its signature, beside it, verifies
    over it by the pinned key. So the bytes a node accepts are the bytes the key signed. Raises Unverified (a signature
    that's refused or gone (signature_refused), a digest or signature that doesn't match); a network error, a timeout
    or an image cut short raises as it is (an outage, retried at the next apply). Each build is checked once per
    process, and a refusal stands for the rest of it (the next run checks again)."""
    key = (p.name, src["url"], src[p.checksum])
    if key in _verified:
        return
    if key in _refused:
        raise Unverified(_refused[key])
    try:
        _verify_signed_image(p, src, timeout, workdir)
    except Unverified as e:
        _refused[key] = str(e)
        raise
    _verified.add(key)


def _verify_signed_image(p, src, timeout, workdir):
    """verify_signed_image's check, uncached."""
    keyring = pinned_keyring(p)
    sig_url = src["url"].rsplit("/", 1)[0] + "/" + p.signature.format(build=src["version"])
    try:
        sig = fetch_raw(sig_url)
    except urllib.error.HTTPError as e:   # the image is there: a signature gone is no outage
        if not signature_refused(e):
            raise
        raise Unverified(f"parent {p.name}: no {sig_url.rsplit('/', 1)[1]} beside its image (HTTP {e.code})") from None
    end = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="pvebakery-image-", dir=workdir) as d:
        paths = {n: os.path.join(d, n) for n in ("image", "sig")}
        with open(paths["sig"], "wb") as f:
            f.write(sig)
        h, size = hashlib.new(p.checksum), 0
        with open_stream(src["url"]) as r, open(paths["image"], "wb") as f:
            while chunk := r.read1(CHUNK):   # what has arrived: the deadline is checked at every receive
                size += len(chunk)
                if size > IMAGE_MAX:
                    raise Unverified(f"parent {p.name}: {src['file']} is over {IMAGE_MAX} bytes; not checked")
                if time.monotonic() > end:
                    raise TimeoutError(f"{src['file']}: not fetched within {timeout} s to check its signature")
                h.update(chunk)
                f.write(chunk)
            check_whole(r, size, src["file"])   # before the digest: a cut connection isn't tampering
        if h.hexdigest() != src[p.checksum]:
            raise Unverified(f"parent {p.name}: {src['file']} as fetched has {p.checksum} {h.hexdigest()[:12]}..., "
                             f"not its checksum file's {src[p.checksum][:12]}...")
        sqv_check(p, keyring, paths["sig"], paths["image"],
                  f"{p.signature.format(build=src['version'])} doesn't verify {src['file']}")


def vkey(v):
    """Sort key for Debian-style versions as these sources use them (2.1.292-1, 13.6-1, 20261015-2632)."""
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.findall(r"\d+|[A-Za-z]+", v)]


def parse_cloud_index(index, build_re, folder="{build}", entry=None):
    """Newest build in a cloud image index: the highest, by vkey (the order the lifecycle prunes in), of the builds
    whose folder is <folder> with {build} all <build_re> (a parent's own pattern, so daily/, latest/, release/ and the
    like are never one). With <entry> (a file name with {build}), a flat listing instead: the builds whose file, not
    folder, is <entry> with {build} all <build_re> (so a -latest alias or another variant is never one)."""
    pre, _, post = (entry or folder).partition("{build}")
    builds = re.findall(rf'href="{re.escape(pre)}({build_re}){re.escape(post)}{"" if entry else "/"}"', index)
    if not builds:
        raise ValueError(f"no build {'files' if entry else 'folders'} in the index")
    return max(builds, key=vkey)


def parse_sums(sums, filename, algo, bare=False):
    """<filename>'s digest in a checksum file, <algo> one of parentdefs.CHECKSUMS. Either style a line may take:
    GNU's `<digest>  <file>`, as sha512sum and sha256sum write them, a leading * on the name allowed; or BSD's
    `<ALGO> (<file>) = <digest>`, as sha256sum --tag writes them (Rocky Linux's CHECKSUM, with `# <file>: <n> bytes`
    comment lines between), its algorithm named and only <algo>'s taken. Other lines are skipped. With <bare>, the
    file is <filename>'s own (Alpine's <image>.sha512): a file of one line that's a digest alone, with no file name,
    is that digest; any other is read as above."""
    n = parentdefs.CHECKSUMS[algo]
    digest = re.compile(rf"[0-9a-f]{{{n}}}")
    lines = [x.strip() for x in sums.splitlines() if x.strip()]
    if bare and len(lines) == 1 and digest.fullmatch(lines[0]):
        return lines[0]
    bsd = re.compile(rf"{re.escape(algo.upper())} \((.+)\) = ([0-9a-f]{{{n}}})")
    for line in sums.splitlines():
        m = bsd.fullmatch(line.strip())
        if m:
            if m.group(1) == filename:
                return m.group(2)
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1].removeprefix("*") == filename and digest.fullmatch(parts[0]):
            return parts[0]
    raise ValueError(f"{filename} has no {algo} in the checksum file")


def parse_stanzas(text):
    out = []
    for block in re.split(r"\n\s*\n", text):
        d = {}
        for line in block.splitlines():
            m = re.match(r"([A-Za-z0-9-]+):\s*(.*)", line)
            if m:
                d[m.group(1).lower()] = m.group(2).strip()
        if d:
            out.append(d)
    return out


def parse_pve_template(rows, package):
    """The newest amd64 build of <package> in a Proxmox VE template index: <rows> as the node's API lists it (GET
    /nodes/<node>/aplinfo: dicts with package, version, location or template, sha512sum), or the index's own text. A
    row with no version is skipped; ValueError when none is left."""
    if isinstance(rows, str):
        rows = parse_stanzas(rows)
    rows = [d for d in rows if isinstance(d, dict) and d.get("package") == package   # zstd, or xz (AlmaLinux's)
            and re.search(r"_amd64\.tar\.(zst|xz)$", str(d.get("location") or d.get("template") or ""))]
    if not rows:
        raise ValueError(f"{package} amd64 not in the template index")
    rows = [d for d in rows if d.get("version")]
    if not rows:
        raise ValueError(f"{package} amd64 has no version in the template index")
    best = max(rows, key=lambda d: vkey(str(d["version"])))
    sha = str(best.get("sha512sum") or "")
    if not re.fullmatch(r"[0-9a-f]{128}", sha):
        raise ValueError(f"{package} {best['version']}: the template index has no sha512 for it")
    return {"version": str(best["version"]), "file": str(best.get("location") or best["template"]).rsplit("/", 1)[-1],
            "sha512": sha}


def parse_apt_version(packages, package):
    """The newest version of <package> in an apt Packages index, in dpkg's order (integrity.deb_cmp: 2.0~rc1 is older
    than 2.0, and an epoch comes first), not the index's. A version dpkg wouldn't take is skipped."""
    vers = []
    for d in parse_stanzas(packages):
        if d.get("package") == package and "version" in d:
            try:
                integrity.deb_split(d["version"])
            except ValueError:
                continue
            vers.append(d["version"])
    if not vers:
        raise ValueError(f"{package} not in the index, or with no version dpkg would take")
    return max(vers, key=functools.cmp_to_key(integrity.deb_cmp))


def notes_sha(marker):
    """The release notes' own SHA line for <marker> (actions/runner's notes publish "<!-- BEGIN SHA linux-x64 -->
    <hash> <!-- END SHA linux-x64 -->"); one in another shape (empty markers, a sha256: prefix, a hash that isn't 64
    hex digits) doesn't match and isn't compared, so a change of the notes' format can't stop the builds."""
    m = re.escape(marker)
    return re.compile(rf"<!-- BEGIN SHA {m} -->\s*([0-9a-fA-F]{{64}})\s*<!-- END SHA {m} -->")


def parse_github_release(release, asset, marker=None):
    """A repository's latest release (GitHub's JSON) → {version, sha256}: its tag without a leading v, and the
    SHA-256 of the asset named <asset> ({version} substituted) from its `digest`, which GitHub computes when the asset
    is uploaded. Both go into the build's steps (where the download is checked before it's unpacked), so both are
    checked strictly here: a tag that isn't [v]<x.y.z>, no digest, or one that isn't sha256:<64 hex>, raises, and so
    does a release body whose own SHA line for <marker> (if given) disagrees."""
    rel = json.loads(release)
    tag = rel.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"latest release tag {tag!r} isn't [v]<x.y.z>")
    version = tag.removeprefix("v")
    name = asset.replace("{version}", version)
    assets = [a for a in rel.get("assets") or [] if isinstance(a, dict) and a.get("name") == name]
    if len(assets) != 1:
        raise ValueError(f"release {tag} has {len(assets)} assets named {name}, not 1")
    digest = assets[0].get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"release {tag}'s {name} has no sha256 digest ({digest!r})")
    sha = digest.split(":", 1)[1]
    notes = notes_sha(marker).findall(rel.get("body") or "") if marker else []
    if any(n.lower() != sha for n in notes):
        raise ValueError(f"release {tag}: the notes' {marker} SHA-256 {notes} isn't the asset's digest {sha}")
    return {"version": version, "sha256": sha}


def resolve(source):
    """Current version of one dependency source (a parent, or one of pvebakery.yaml's `sources`), as {version, …}.
    Raises on any network or parse error.

    The dry run only reads these indexes (over HTTPS; the Proxmox one is the node's own signed copy), so a tampered
    index can at most start or skip a build. The build checks each one properly before using it (the parent cache: the
    digest from its checksum file, signature-checked where the upstream signs it (resolve_parent), pveam's signed
    index; an apt source: the component's apt, with the repository's key),
    except a github-release: the component that downloads it checks it against the SHA-256 this resolves from
    api.github.com (over TLS), if it takes that field (`check` doesn't require it), so that hash is only as good as
    GitHub's record of the upload."""
    if config.SOURCES_FIXTURE:
        with open(config.SOURCES_FIXTURE, encoding="utf-8") as f:
            return json.load(f)[source]
    if source in parentdefs.BUILTIN:
        return resolve_parent(parentdefs.BUILTIN[source])
    spec = config.SOURCES.get(source)
    if spec is None:
        raise ValueError(f"unknown source {source} (not a parent, nor in pvebakery.yaml's sources)")
    if spec["type"] == "apt":
        return {"version": safe_version(parse_apt_version(fetch(spec["index"]), spec["package"]))}
    if spec["type"] == "github-release":
        return parse_github_release(fetch(f"{config.GITHUB_API}{spec['repo']}/releases/latest"), spec["asset"],
                                    spec["notes_sha"])
    raise ValueError(f"source {source}: unknown type {spec['type']}")


def resolve_parent(p):
    """A built-in parent's newest build (<p> its parentdefs.Parent): {version, file, and the digest under its
    algorithm's name; url for a cloud image}. The file must be one of p's names (file_re), or it couldn't be pruned
    or checked later: raises otherwise. A cloud image's checksum file with a `signature` over it is used only once sqv
    has checked that signature against the pinned key (verify_signed): one that doesn't verify, or is missing or refused
    (signature_refused), raises Unverified, so the parent fails and keeps what's cached. A signature over the image
    itself (p.signs "image") can only be checked over the image: verify_signed_image, before a node downloads it
    (parents.cache_parent)."""
    if p.source == "cloud-index":
        flat = p.folder == ""   # every build's file directly in the index, beside one checksum file or its own
        build = parse_cloud_index(fetch(p.index), p.build_re, p.folder, (p.remote or p.file) if flat else None)
        d, f = "" if flat else p.folder.format(build=build) + "/", p.file.format(build=build)
        remote = (p.remote or p.file).format(build=build)   # its name upstream; cached as f
        sums_name = p.sums.format(build=build)
        if p.signature and p.signs == "sums":   # the checksum file only once its signature checks out
            sums = fetch_raw(f"{p.index}{d}{sums_name}")
            sig_name = p.signature.format(build=build)
            try:
                sig = fetch_raw(f"{p.index}{d}{sig_name}")
            except urllib.error.HTTPError as e:   # its checksum file is there: a signature gone is no outage
                if not signature_refused(e):
                    raise
                raise Unverified(f"parent {p.name}: no {sig_name} beside {sums_name} (HTTP {e.code})") from None
            verify_signed(p, sums, sig)
            sums = sums.decode("utf-8", "replace")
        else:   # no signature upstream (Debian's), or one over the image (verify_signed_image's): HTTPS alone here
            sums = fetch(f"{p.index}{d}{sums_name}")
        src = {"version": build, "file": f, "url": f"{p.index}{d}{remote}",
               p.checksum: parse_sums(sums, remote, p.checksum, bare=sums_name != p.sums)}
    elif p.source == "pve-template":
        # The node's own template index (pveam update fetches it and checks Proxmox's signature on it; Proxmox
        # runs that daily), not a fresh download: Proxmox serves the index over plain HTTP. What's left: pveam update
        # still fetches it over HTTP, and a signature doesn't prove an index is current, so replaying an older
        # signed index could hold the parent at an older signed template (not pick an arbitrary one)
        src = parse_pve_template(pve.pvesh_json("get", f"/nodes/{pve.here()}/aplinfo"), p.package)
        safe_version(src["version"])
    else:
        raise ValueError(f"parent {p.name}: unknown source {p.source}")
    if not p.file_re.fullmatch(src["file"]):
        raise ValueError(f"parent {p.name}: {src['file']} isn't one of its file names")
    return src


def safe_version(v):
    """A version from a remote index goes into step scripts as a parameter: only Debian version characters, and a
    digit first (Debian policy 5.6.12), so it can't read as an option. Every built-in parent's build fits (AlmaLinux's
    cloud 10.3-20261207.0 and template 20250930 too)."""
    if not isinstance(v, str) or not re.fullmatch(r"[0-9][A-Za-z0-9.+~:-]{0,63}", v):
        raise ValueError(f"version {v!r} has characters a Debian version doesn't")
    return v
