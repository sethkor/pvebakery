"""pvebakery.parentdefs: the built-in parent images, one descriptor each (BUILTIN), the security indexes their builds
are matched against (SECURITY), the CVE scanners their test instances run (SCANNERS), and the questions the rest of
pvebakery asks about them: which recipe kind a parent is for, how its newest build is found and checked, which security
index its images take fixes from, which scanner reports their vulnerabilities, and which file names in the storage are
a parent's (so only those are pruned or deleted).

Parents are built in, never site config: a new parent is a new entry here, and a new name for recipes' `parent:`.
Standard library only (config imports it).
"""
import os
import re
from dataclasses import dataclass

# The signing keys of the parents' checksum files (Parent.keyring), shipped beside this module, binary (dearmored)
KEYS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keys")

# The checksum algorithms a parent's upstream may publish, each with its digest's length in hex digits.
CHECKSUMS = {"sha512": 128, "sha256": 64}


@dataclass(frozen=True)
class SecurityIndex:
    """One built-in security index: the archive whose newer versions of an image's packages make its pipeline due.

    name      its key: in the daily run's record and alert (`source:<name>`), in a --sources-file (tests), and kept
              from site config sources (config checks that)
    family    the package family it lists (deb: an apt Packages index; rpm: a repository's updateinfo, its security
              advisories; apk: Alpine's secdb, each origin's fixed versions); a parent's family must match it
    urls      the index itself, one url per archive component, read as one index, a package's newest version across
              them winning: deb, an xz-compressed Packages file each (Debian's main; Ubuntu's main and universe); rpm,
              each repository's repomd.xml (AlmaLinux's and Rocky Linux's BaseOS and AppStream), whose updateinfo
              it names and checks; apk, each repository's secdb file (https://secdb.alpinelinux.org/<release>/
              <repository>.json), read with the same release's and repository's APKINDEX (integrity.apk_index)
    title     how an alert names it
    minimum   fewer packages than this parsed from any one of its urls is a format change, not "no fixes": refused
    """
    name: str
    family: str
    urls: tuple
    title: str
    minimum: int = 100


SECURITY = {s.name: s for s in (
    SecurityIndex(name="debian-security", family="deb", title="Debian's security index",
                  urls=("https://deb.debian.org/debian-security/dists/trixie-security/main/binary-amd64/Packages.xz",)),
    # main and universe: the cloud image's packages come from both, and universe's fixes are published here too
    SecurityIndex(name="ubuntu-security", family="deb", title="Ubuntu 24.04's security index",
                  urls=tuple(f"https://security.ubuntu.com/ubuntu/dists/noble-security/{c}/binary-amd64/Packages.xz"
                             for c in ("main", "universe"))),
    # One per Ubuntu release (each release's own -security pocket), so a 26.04 image is never due for a 24.04 fix.
    # resolute-security: main 4313 packages, universe 2927 (checked 2026-12-17)
    SecurityIndex(name="ubuntu-resolute-security", family="deb", title="Ubuntu 26.04's security index",
                  urls=tuple(f"https://security.ubuntu.com/ubuntu/dists/resolute-security/{c}/binary-amd64/Packages.xz"
                             for c in ("main", "universe"))),
    # BaseOS and AppStream: the cloud image's packages come from both. Each repository's updateinfo (the advisories
    # dnf itself reads), its security ones only; the same metadata the build's dnf sees, where Alma's OVAL can lag it
    SecurityIndex(name="almalinux-security", family="rpm", title="AlmaLinux's security advisories",
                  urls=tuple(f"https://repo.almalinux.org/almalinux/10/{r}/x86_64/os/repodata/repomd.xml"
                             for r in ("BaseOS", "AppStream"))),
    # Rocky Linux's, the same way: BaseOS's and AppStream's updateinfo, each a security advisory (RLSA) per entry with
    # its severity and CVEs (checked 2026-12-17)
    SecurityIndex(name="rocky-security", family="rpm", title="Rocky Linux's security advisories",
                  urls=tuple(f"https://dl.rockylinux.org/pub/rocky/10/{r}/x86_64/os/repodata/repomd.xml"
                             for r in ("BaseOS", "AppStream"))),
    # Alpine's secdb, one per release (as Ubuntu's are), main and community: the cloud image's cloud-init and the
    # guest agent a VM build installs come from community. Each file lists its origins' fixed versions with their
    # CVEs, no severity and no signature (HTTPS only); main 298 origins with a fix in 3.25, community 516 (checked
    # 2026-12-17), so each url gives well over `minimum` binary packages (integrity.apk_index)
    SecurityIndex(name="alpine-3.25-security", family="apk", title="Alpine 3.25's secdb",
                  urls=tuple(f"https://secdb.alpinelinux.org/v3.25/{r}.json" for r in ("main", "community"))),
    # 3.24's community repository reached end of support on 2026-11-01 (main is supported to 2028-06-01;
    # https://alpinelinux.org/releases.json, checked 2026-12-17): its secdb file is still published and still read,
    # but gets no fixes after that date
    SecurityIndex(name="alpine-3.24-security", family="apk", title="Alpine 3.24's secdb",
                  urls=tuple(f"https://secdb.alpinelinux.org/v3.24/{r}.json" for r in ("main", "community"))),
)}


@dataclass(frozen=True)
class CveScanner:
    """One built-in CVE scanner: what a test instance runs to count the vulnerabilities with a fix in its image.

    name      its key: a parent's `scanner`, and the implementation integrity.CVE_SCANS runs (script and parser)
    family    the package family it reads (deb: dpkg's status; rpm: rpm's database; apk: apk's installed database;
              each against the distribution's own advisories); a parent's family must match it
    title     how the docs and a log line name it
    memory    the least memoryMiB a test instance running it needs (with less, `check` refuses a VM pipeline and
              warns for a container one: schema.memory_short), and why, for its message; 0 for no minimum
    """
    name: str
    family: str
    title: str
    memory: int = 0
    memory_why: str = ""


SCANNERS = {s.name: s for s in (
    CveScanner(name="debsecan", family="deb", title="debsecan (Debian's security tracker)"),
    # oscap evaluating the USN OVAL peaks near 1 GiB RSS: in a 1024 MiB VM the kernel killed it, taking the guest
    # agent's cgroup with it
    CveScanner(name="ubuntu-oval", family="deb", title="oscap with Canonical's USN OVAL (Ubuntu security notices)",
               memory=2048, memory_why="its CVE scan (oscap evaluating the USN OVAL) peaks near 1 GiB and is killed "
                                       "out of memory with less"),
    # The same oscap evaluation as ubuntu-oval (integrity.OVAL_SCAN), with AlmaLinux's ALSA OVAL: a sixth of the
    # USN file's size (16 MB against Noble's, checked 2026-12-16), so no memory minimum until a build measures one
    CveScanner(name="almalinux-oval", family="rpm", title="oscap with AlmaLinux's ALSA OVAL (AlmaLinux security "
                                                          "advisories)"),
    # Rocky Linux publishes no EL10 OVAL (dl.rockylinux.org/pub/oval/ lists rlsa-8 and rlsa-9 only, checked
    # 2026-12-17), so its scan asks the test instance's own dnf which security advisories it lacks, with their CVEs
    # (integrity.UPDATEINFO_SCAN): the same updateinfo the security index reads
    CveScanner(name="rocky-updateinfo", family="rpm", title="dnf updateinfo (Rocky Linux security advisories)"),
    # Alpine publishes no OVAL and its apk has no CVE query: the test instance lists its installed packages (apk's
    # database, each with its origin and release), and pvebakery matches them against that release's secdb, main and
    # community, in apk's version order (integrity.APK_SCAN). secdb has no severity, so high and remote are unknown
    CveScanner(name="alpine-secdb", family="apk", title="Alpine's secdb against apk's installed database"),
)}


@dataclass(frozen=True)
class Parent:
    """One built-in parent image.

    name      the recipes' `parent:`, and its source name (resolve, the dry run's `resolved`, parents.json)
    kind      the recipe kind it's for: vm (a disk image into <storage>:import) or lxc (a template into :vztmpl)
    family    the package family its builds, seals and scans assume (integrity.FAMILIES, its profile: the upgrade,
              seals, package list, version order and the rest): deb (apt and dpkg), rpm (dnf and rpm) or apk
              (apk-tools, OpenRC and BusyBox, its bootstrap putting bash in a build instance); its
              security index lists the same family, and its CVE scanner reads it
    distro    the distribution: debian, ubuntu, almalinux, rocky or alpine. Picks what the seal's no-updates step
              adds to its family's (integrity.no_updates, NO_UPDATES_DISTRO), a container's network file the baseline
              skips (BASELINE_SKIP_LXC_NET) and a VM's files it skips (BASELINE_SKIP_VM_DISTRO); a distribution in none
              of them adds nothing
    snapd     whether its images ship snapd: the seal then purges it unless the recipe sets `keepSnapd: true`
    security  the name of its security index (SECURITY): its pipelines are due when that index holds a newer version
              of a package in their newest image, and only that index's fixes count for them
    scanner   the name of its CVE scanner (SCANNERS), run in each test instance; "" for none: its images' CVEs are
              then recorded as unknown, never as zero
    source    how its newest build is found:
              cloud-index: a directory index over HTTPS with one folder per build (`folder`, {build} substituted, the
                build `build_re`, a pattern with no capturing group, its newest the highest version as upstream.vkey
                orders them), holding the image (`remote`, {build} substituted; "" when it's `file`) and a checksum
                file (`sums`, `checksum`'s algorithm) that names it; the image is cached as `file` ({build}
                substituted), so each build has its own name, with the extension Proxmox reads its format from.
                `folder` "" is a flat listing: every build's image directly in the index, found by its own file name
                (`remote` or `file`, {build} the build), beside one checksum file for them all (AlmaLinux's, Rocky
                Linux's), or one per image (`sums` with {build}: Alpine's <image>.sha512, a bare digest);
              pve-template: the node's own Proxmox VE template index (pveam's, signature-checked), the newest amd64
                build of `package`, with the sha512 the index records
    file_re   a cached build's file name, its version the first group: what's pruned and what may be deleted
    checksum  the algorithm the upstream publishes, the download is checked with and each build checks the cached
              file with (CHECKSUMS); a pve-template parent's is sha512, the only digest pveam's index records
    signature a cloud-index parent's detached OpenPGP signature (ASCII-armored or binary), the file name beside
              `sums` ({build} substituted); "" for a parent whose upstream signs none (Debian's): its checksum file is
              then trusted on HTTPS alone
    signs     what `signature` is over: "sums", the checksum file (upstream.resolve_parent checks it with sqv before
              taking a digest from it), or "image", the image itself (Alpine's): its checksum file is then read over
              HTTPS, and before any node downloads the image, parents.cache_parent has
              upstream.verify_signed_image fetch it and check that it hashes to that digest and that the signature
              over it verifies
    signer    the fingerprint (40 hex digits) of the primary key that signs it, pinned from the distribution's own
              documentation; `keyring` must hold that one key and sqv must name it as the signer
    keyring   the binary keyring (KEYS, a file name in lib/pvebakery/keys/) holding the signer's public key alone
    """
    name: str
    kind: str
    family: str
    distro: str
    source: str
    file_re: re.Pattern
    security: str
    scanner: str = ""
    snapd: bool = False
    checksum: str = "sha512"
    index: str = ""
    folder: str = "{build}"
    build_re: str = ""
    remote: str = ""
    file: str = ""
    sums: str = ""
    signature: str = ""
    signs: str = "sums"
    signer: str = ""
    keyring: str = ""
    package: str = ""


BUILTIN = {p.name: p for p in (
    Parent(name="debian-13-genericcloud", kind="vm", family="deb", distro="debian", source="cloud-index",
           # Debian's dated build folders (never daily/ or latest/: a dated build is the one its SHA512SUMS covers)
           # Debian signs no SHA512SUMS for its cloud images (none beside it, checked 2026-12-16): HTTPS alone
           index="https://cloud.debian.org/images/cloud/trixie/", build_re=r"\d{8}-\d{4}",
           file="debian-13-genericcloud-amd64-{build}.qcow2", sums="SHA512SUMS", checksum="sha512",
           file_re=re.compile(r"debian-13-genericcloud-amd64-(\d{8}-\d{4})\.qcow2"), security="debian-security",
           scanner="debsecan"),
    # Proxmox's template, in <storage>:vztmpl (never its copy in local:vztmpl: not ours)
    Parent(name="debian-13-standard", kind="lxc", family="deb", distro="debian", source="pve-template",
           package="debian-13-standard",
           checksum="sha512", file_re=re.compile(r"debian-13-standard_(\d+\.\d+-\d+)_amd64\.tar\.zst"),
           security="debian-security", scanner="debsecan"),
    Parent(name="ubuntu-24.04-server-cloudimg", kind="vm", family="deb", distro="ubuntu", source="cloud-index",
           # Ubuntu's dated build folders, release-YYYYMMDD with an occasional .N point release (never release/,
           # which mirrors the newest). Each holds the same file name, a qcow2 named .img, which Proxmox's import
           # storage refuses: cached as .qcow2 under its build's name
           index="https://cloud-images.ubuntu.com/releases/noble/", folder="release-{build}",
           build_re=r"\d{8}(?:\.\d+)?", remote="ubuntu-24.04-server-cloudimg-amd64.img",
           file="ubuntu-24.04-server-cloudimg-amd64-{build}.qcow2", sums="SHA256SUMS", checksum="sha256",
           # Canonical's cloud image key ("UEC Image Automatic Signing Key"), its fingerprint from Ubuntu's "Verify an
           # image checksum" (ubuntu.com/docs/public-images, checked 2026-12-16)
           signature="SHA256SUMS.gpg", signer="D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81",
           keyring="ubuntu-cloud-images.gpg",
           file_re=re.compile(r"ubuntu-24\.04-server-cloudimg-amd64-(\d{8}(?:\.\d+)?)\.qcow2"),
           security="ubuntu-security", scanner="ubuntu-oval", snapd=True),
    # Proxmox's Ubuntu 24.04 template, from the same signed index as Debian's (versions 24.04-<build>, checked
    # 2026-12-11: 24.04-2). No snapd, cloud-init or unattended-upgrades in it
    Parent(name="ubuntu-24.04-standard", kind="lxc", family="deb", distro="ubuntu", source="pve-template",
           package="ubuntu-24.04-standard",
           checksum="sha512", file_re=re.compile(r"ubuntu-24\.04-standard_(24\.04-\d+(?:\.\d+)?)_amd64\.tar\.zst"),
           security="ubuntu-security", scanner="ubuntu-oval"),
    # Ubuntu 26.04 LTS (resolute), as 24.04's: the same layout of release-YYYYMMDD folders (release-20261212 the
    # newest, checked 2026-12-17), each holding ubuntu-26.04-server-cloudimg-amd64.img, SHA256SUMS and
    # SHA256SUMS.gpg, signed by the same Canonical key (sqv named it, checked 2026-12-17). The image ships snapd
    # (2.78, release-20261212's manifest), with no other package depending on it in resolute's main
    Parent(name="ubuntu-26.04-server-cloudimg", kind="vm", family="deb", distro="ubuntu", source="cloud-index",
           index="https://cloud-images.ubuntu.com/releases/resolute/", folder="release-{build}",
           build_re=r"\d{8}(?:\.\d+)?", remote="ubuntu-26.04-server-cloudimg-amd64.img",
           file="ubuntu-26.04-server-cloudimg-amd64-{build}.qcow2", sums="SHA256SUMS", checksum="sha256",
           signature="SHA256SUMS.gpg", signer="D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81",
           keyring="ubuntu-cloud-images.gpg",
           file_re=re.compile(r"ubuntu-26\.04-server-cloudimg-amd64-(\d{8}(?:\.\d+)?)\.qcow2"),
           security="ubuntu-resolute-security", scanner="ubuntu-oval", snapd=True),
    # Proxmox's Ubuntu 26.04 template, from the same signed index (26.04-1, checked 2026-12-17; the index also lists
    # ubuntu-26.10-standard, another package). No snapd, cloud-init or unattended-upgrades in it (its file list,
    # checked 2026-12-17)
    Parent(name="ubuntu-26.04-standard", kind="lxc", family="deb", distro="ubuntu", source="pve-template",
           package="ubuntu-26.04-standard",
           checksum="sha512", file_re=re.compile(r"ubuntu-26\.04-standard_(26\.04-\d+(?:\.\d+)?)_amd64\.tar\.zst"),
           security="ubuntu-resolute-security", scanner="ubuntu-oval"),
    # AlmaLinux's GenericCloud image (cloud-init; default user almalinux), a flat listing with one CHECKSUM (sha256)
    # for every file in it. The build is <minor release>-<date>.<n> (10.3-20261207.0); the -latest alias and the ext4
    # variant never match build_re
    Parent(name="almalinux-10-genericcloud", kind="vm", family="rpm", distro="almalinux", source="cloud-index",
           index="https://repo.almalinux.org/almalinux/10/cloud/x86_64/images/", folder="",
           build_re=r"10\.\d+-\d{8}\.\d+", file="AlmaLinux-10-GenericCloud-{build}.x86_64.qcow2", sums="CHECKSUM",
           checksum="sha256",
           # CHECKSUM.asc: a detached, ASCII-armored signature (not a clearsigned CHECKSUM), by the AlmaLinux 10 key,
           # its fingerprint from almalinux.org/security (checked 2026-12-16)
           signature="CHECKSUM.asc", signer="EE6DB7B98F5BF5EDD9DA0DE5DEE5C11CC2A1E572", keyring="almalinux-10.gpg",
           file_re=re.compile(r"AlmaLinux-10-GenericCloud-(10\.\d+-\d{8}\.\d+)\.x86_64\.qcow2"),
           security="almalinux-security", scanner="almalinux-oval"),
    # Proxmox's AlmaLinux 10 template (the linuxcontainers.org build it publishes as almalinux-10-default, an xz
    # tarball; version a date, 20250930 checked 2026-12-16), from the same signed index as Debian's. No cloud-init
    Parent(name="almalinux-10-standard", kind="lxc", family="rpm", distro="almalinux", source="pve-template",
           package="almalinux-10-default",
           checksum="sha512", file_re=re.compile(r"almalinux-10-default_(\d{8})_amd64\.tar\.xz"),
           security="almalinux-security", scanner="almalinux-oval"),
    # Rocky Linux's GenericCloud image, its Base variant (one root partition; the LVM variant and the .latest aliases
    # never match), a flat listing as AlmaLinux's with one CHECKSUM for every file in it, in BSD style
    # (`SHA256 (<file>) = <digest>`, upstream.parse_sums). The build is <minor release>-<date>.<n> (10.3-20261112.0,
    # checked 2026-12-17). cloud-init is in it by Rocky's forum (a reply citing its kiwi description and a 10.2 test; a
    # 10.2 report of it missing went unconfirmed); its default user is cloud-user or rocky: neither checked on a booted
    # image yet
    Parent(name="rocky-10-genericcloud", kind="vm", family="rpm", distro="rocky", source="cloud-index",
           index="https://dl.rockylinux.org/pub/rocky/10/images/x86_64/", folder="",
           build_re=r"10\.\d+-\d{8}\.\d+", file="Rocky-10-GenericCloud-Base-{build}.x86_64.qcow2", sums="CHECKSUM",
           checksum="sha256",
           # CHECKSUM.asc: a detached, ASCII-armored signature by the Rocky Linux 10 release key, its fingerprint from
           # rockylinux.org/resources/gpg-key-info (checked 2026-12-17, and sqv names it for the published CHECKSUM)
           signature="CHECKSUM.asc", signer="FC226859C0860BF0DDB95B085B106C736FEDFC85", keyring="rocky-10.gpg",
           file_re=re.compile(r"Rocky-10-GenericCloud-Base-(10\.\d+-\d{8}\.\d+)\.x86_64\.qcow2"),
           security="rocky-security", scanner="rocky-updateinfo"),
    # Proxmox's Rocky Linux 10 template (the linuxcontainers.org build it publishes as rockylinux-10-default, an xz
    # tarball; version a date, 20251001 checked 2026-12-17), from the same signed index as Debian's. No cloud-init
    Parent(name="rocky-10-standard", kind="lxc", family="rpm", distro="rocky", source="pve-template",
           package="rockylinux-10-default",
           checksum="sha512", file_re=re.compile(r"rockylinux-10-default_(\d{8})_amd64\.tar\.xz"),
           security="rocky-security", scanner="rocky-updateinfo"),
    # Alpine 3.25's cloud-init image (Alpine's generic build for NoCloud: cloud-init from community, default user
    # alpine, no qemu-guest-agent, which the build's user data installs), a flat listing of every 3.25 build. Its
    # build is the image's own name between alpine- and .qcow2, the release and the image's revision, which isn't
    # always r0 (alpine-3.25.1-x86_64-cloudinit-r0.qcow2 the newest, checked 2026-12-17). Limine boots it under BIOS
    # and UEFI alike; the -metal- and -tiny- variants never match. Beside each image, <image>.sha512 (a bare digest, no
    # file name) and <image>.asc, a detached signature over the image itself, not over a checksum file, by the cloud
    # images' key F26ADFADBAE702EF7AF637459DA7EF23BFFCDF22, its fingerprint from https://alpinelinux.org/cloud/ (the
    # key: https://alpinelinux.org/keys/tomalok.asc; sqv names it for alpine-3.25.1-x86_64-cloudinit-r0.qcow2,
    # checked 2026-12-17), not the release ISOs' key. 3.25, not 3.24: 3.24's community, where cloud-init and the
    # agent come from, reached end of support on 2026-11-01 (https://alpinelinux.org/releases.json, checked
    # 2026-12-17)
    Parent(name="alpine-3.25-cloudinit", kind="vm", family="apk", distro="alpine", source="cloud-index",
           index="https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/cloud/", folder="",
           build_re=r"3\.25\.\d+-x86_64-cloudinit-r\d+", file="alpine-{build}.qcow2",
           sums="alpine-{build}.qcow2.sha512", checksum="sha512", signature="alpine-{build}.qcow2.asc",
           signs="image", signer="F26ADFADBAE702EF7AF637459DA7EF23BFFCDF22", keyring="alpine-cloud-images.gpg",
           file_re=re.compile(r"alpine-(3\.25\.\d+-x86_64-cloudinit-r\d+)\.qcow2"),
           security="alpine-3.25-security", scanner="alpine-secdb"),
    # Proxmox's Alpine 3.24 template (the linuxcontainers.org build it publishes as alpine-3.24-default, an xz tarball;
    # version a date, 20261105 checked 2026-12-17, holding Alpine 3.24.4), from the same signed index as Debian's. No
    # cloud-init, bash or python3 in it (its file list, checked 2026-12-17). Still 3.24: the index has no
    # alpine-3.25-default yet (checked 2026-12-17)
    Parent(name="alpine-3.24-standard", kind="lxc", family="apk", distro="alpine", source="pve-template",
           package="alpine-3.24-default",
           checksum="sha512", file_re=re.compile(r"alpine-3\.24-default_(\d{8})_amd64\.tar\.xz"),
           security="alpine-3.24-security", scanner="alpine-secdb"),
)}


def named_parents(tree):
    """The parents the recipes in <tree> name: every recipe version's `parent`, enabled or not, used by a pipeline or
    not. The ones cached (parents.cache); a built-in parent not in it keeps no build (distribution.distribute)."""
    return {r["parent"] for vs in tree["recipes"].values() for r in vs.values()}


def parent_of_file(name):
    """The built-in parent whose cached build <name> (a bare file name) is, or None: only these are a parent's files."""
    return next((p for p in BUILTIN.values() if p.file_re.fullmatch(name)), None)


def security_of(parent):
    """The security index (SECURITY) built-in parent <parent>'s images take fixes from."""
    return SECURITY[BUILTIN[parent].security]


def scanner_of(parent):
    """The CVE scanner (SCANNERS) built-in parent <parent>'s test instances run, or None: it has none."""
    name = BUILTIN[parent].scanner
    return SCANNERS[name] if name else None
