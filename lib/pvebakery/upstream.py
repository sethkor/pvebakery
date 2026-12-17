"""pvebakery.upstream: the dependency sources a recipe resolves (the parent images, built in; packages and releases,
pvebakery.yaml's `sources`), fetched and parsed: resolve().

A name used from another of pvebakery's modules is read as that module's attribute (config.CFG, pve.pvesh) at each
call, which is where tests patch it.
"""
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request

from pvebakery import config, parentdefs, pgpkey, pve


# ---- dependency sources ----------------------------------------------------------------------------------

def fetch_raw(url):
    """<url>'s body, as bytes: what a signature is checked over."""
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    with urllib.request.urlopen(req, timeout=config.TIMEOUT) as r:
        return r.read()


def fetch(url):
    return fetch_raw(url).decode("utf-8", "replace")


SQV = "/usr/bin/sqv"   # Sequoia's signature verifier: apt's and pveam's on Proxmox VE 9 (pve-manager depends on it)


class Unverified(ValueError):
    """A parent's signed checksum file that doesn't verify by its pinned key (a bad or missing signature, another
    key's, its keyring wrong, sqv missing or failing): may be tampering, so the daily run warns at once, not after
    warn.source_down_days as for a source it can't reach. A ValueError, so every caller still fails closed."""


def verify_signed(p, data, sig):
    """Check <sig> (bytes: an OpenPGP detached signature, armored or binary) over <data> (bytes: parent <p>'s
    checksum file) with sqv, against p.keyring, which must hold p.signer's key alone; raises Unverified if it doesn't
    verify, and sqv must name p.signer as the key that signed (not only exit 0)."""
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
    with tempfile.TemporaryDirectory(prefix="pvebakery-sums-") as d:
        paths = {n: os.path.join(d, n) for n in ("sums", "sig")}
        for n, b in (("sums", data), ("sig", sig)):
            with open(paths[n], "wb") as f:
                f.write(b)
        try:
            r = subprocess.run([SQV, "--keyring", keyring, paths["sig"], paths["sums"]], capture_output=True,
                               text=True, errors="replace", timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Unverified(f"parent {p.name}: sqv didn't run ({type(e).__name__}: {e})") from None
    if r.returncode != 0:
        detail = " ".join((r.stderr or r.stdout).split())[-300:]
        raise Unverified(f"parent {p.name}: {p.signature} doesn't verify {p.sums} (sqv exit {r.returncode}: {detail})")
    signers = {line.strip().upper() for line in r.stdout.splitlines() if line.strip()}
    if p.signer not in signers:
        raise Unverified(f"parent {p.name}: sqv names {sorted(signers)} as the signer, not the pinned {p.signer}")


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


def parse_sums(sums, filename, algo):
    """<filename>'s digest in a checksum file, <algo> one of parentdefs.CHECKSUMS. Either style a line may take:
    GNU's `<digest>  <file>`, as sha512sum and sha256sum write them, a leading * on the name allowed; or BSD's
    `<ALGO> (<file>) = <digest>`, as sha256sum --tag writes them (Rocky Linux's CHECKSUM, with `# <file>: <n> bytes`
    comment lines between), its algorithm named and only <algo>'s taken. Other lines are skipped."""
    n = parentdefs.CHECKSUMS[algo]
    digest = re.compile(rf"[0-9a-f]{{{n}}}")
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
    /nodes/<node>/aplinfo: dicts with package, version, location or template, sha512sum), or the index's own text."""
    if isinstance(rows, str):
        rows = parse_stanzas(rows)
    rows = [d for d in rows if isinstance(d, dict) and d.get("package") == package   # zstd, or xz (AlmaLinux's)
            and re.search(r"_amd64\.tar\.(zst|xz)$", str(d.get("location") or d.get("template") or ""))]
    if not rows:
        raise ValueError(f"{package} amd64 not in the template index")
    best = max(rows, key=lambda d: vkey(str(d["version"])))
    sha = str(best.get("sha512sum") or "")
    if not re.fullmatch(r"[0-9a-f]{128}", sha):
        raise ValueError(f"{package} {best['version']}: the template index has no sha512 for it")
    return {"version": str(best["version"]), "file": str(best.get("location") or best["template"]).rsplit("/", 1)[-1],
            "sha512": sha}


def parse_apt_version(packages, package):
    """The newest version of <package> in an apt Packages index (by version, not by order)."""
    vers = [d["version"] for d in parse_stanzas(packages) if d.get("package") == package and "version" in d]
    if not vers:
        raise ValueError(f"{package} not in the index")
    return max(vers, key=vkey)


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
    or checked later: raises otherwise. A cloud image's checksum file with a `signature` is used only once sqv has
    checked that signature against the pinned key (verify_signed): one that doesn't verify, or is missing (404),
    raises Unverified, so the parent fails and keeps what's cached."""
    if p.source == "cloud-index":
        flat = p.folder == ""   # every build's file directly in the index, one checksum file for them all
        build = parse_cloud_index(fetch(p.index), p.build_re, p.folder, (p.remote or p.file) if flat else None)
        d, f = "" if flat else p.folder.format(build=build) + "/", p.file.format(build=build)
        remote = (p.remote or p.file).format(build=build)   # its name upstream; cached as f
        if p.signature:   # the checksum file only once its signature checks out, by the pinned key
            sums = fetch_raw(f"{p.index}{d}{p.sums}")
            try:
                sig = fetch_raw(f"{p.index}{d}{p.signature}")
            except urllib.error.HTTPError as e:   # its checksum file is there: a signature gone is no outage
                if e.code != 404:
                    raise
                raise Unverified(f"parent {p.name}: no {p.signature} beside {p.sums} (HTTP 404)") from None
            verify_signed(p, sums, sig)
            sums = sums.decode("utf-8", "replace")
        else:   # no signature upstream (Debian's): HTTPS alone
            sums = fetch(f"{p.index}{d}{p.sums}")
        src = {"version": build, "file": f, "url": f"{p.index}{d}{remote}",
               p.checksum: parse_sums(sums, remote, p.checksum)}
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
