# Contributing

Thanks for your interest. pvebakery starts with a narrow front door, and this page says why.

## Issues and questions

- **Bugs** and **component or recipe requests**: through the
  [issue forms](https://github.com/sethkor/pvebakery/issues/new/choose) only (blank issues are off). Redact addresses,
  host and node names, MACs, VMIDs you'd recognise, keys and tokens from anything you paste.
- **Questions**, ideas and show-and-tell: [Discussions](https://github.com/sethkor/pvebakery/discussions).
- **Vulnerabilities**: privately, never in an issue: [SECURITY.md](SECURITY.md).

## Pull requests

For now, **pull requests are limited to collaborators**. Outside pull requests will open up once the review setup
below is settled; until then, an issue or a discussion is the way to propose a change.

Why: changes here are reviewed with the help of an AI agent, and an outside diff is untrusted input to that
reviewer (prompt injection) until its review setup is settled. pvebakery runs as root on Proxmox VE nodes and builds
the images every guest boots from, so the review has to be trustworthy before outside code goes through it.

When they do open:

- **One change per pull request**, with tests and docs in the same PR.
- **Standard library and PyYAML only.** pvebakery is Python 3 (the node's own python3) and Debian's `python3-yaml`,
  nothing else and nothing from pip, so it installs on a Proxmox VE node with `apt` and is easy to audit. Anything
  it runs on the node (`qm`, `pct`, `pvesh`, `zfs`, `sqv`) comes with Proxmox VE.
- **Shell that shellcheck can see:** a new script that runs on a node or in a guest goes in a `.sh` file. Some older
  ones are still Python strings (the seal, the baseline and extract scripts); moving one out is a welcome change.
- **No site data:** run `tools/scan-site-data.sh --history --allow tools/site-data-allow .` (CI runs `main`'s copy
  of the scanner with `main`'s `tools/site-data-allow`, so a branch can't weaken or allow its own check), and again
  with `--denylist` your own site's patterns, kept outside the repo (see
  `tools/denylist.example`). Examples use documentation addresses (RFC 5737 `192.0.2.0/24`, RFC 3849 `2001:db8::/32`),
  the documentation MAC block (RFC 7042 `00:00:5e:00:53:xx`), `example.com`/`example.net`, and generic node names
  (`node1`, `node2`), as `examples/README.md` lists.
  It reads file paths and UTF-16 text too, and an address beside a letter or an underscore; a MAC written without its
  separators passes (it looks like a commit id), so list your own in your denylist.
  It also scans binaries' bytes, so a short pattern (an IPv4 or IPv6 address, a MAC) could one day match random bytes
  in one; in a commit, that finding stays in history for good, and the fix is a narrow
  `tools/site-data-allow` entry, merged to `main`, for that exact match (anchored, its dots escaped, as the
  file's header shows). The entry applies to the whole repository and its history, later commits and `--denylist`
  matches included, not only to that binary: before merging one, the reviewer confirms the value isn't an address
  or MAC the site really uses.
- **The repository's About text** (description, website, topics) is edited in `.github/about.json`: an edit made in
  GitHub's settings is put back to what that file says.
- **CI must pass:** shellcheck, Python compile and lint (Python 3.11 and 3.13), the tests (`tests/run.sh`) in Debian
  12 and 13 containers, AWS's own validator on every component (`awstoe`), the site-data scan, and zizmor on the
  workflows and `dependabot.yml` (`.github/workflows/zizmor.yml`). CodeQL (`.github/workflows/codeql.yml`) also
  analyses the Python; its findings go to the Security tab, and it isn't a required check.

## Fuzzing

Three [Atheris](https://github.com/google/atheris) harnesses in `tests/fuzz/` fuzz the parsers that take outside input
most directly: `fuzz_tree_check.py`, the tree check (`schema.check_all`, one document of `examples/hello` at a time),
`fuzz_site_config.py`, the site config (`config.load_config`), and `fuzz_file_source.py`, a `file` secret source's
file (`secretsrc._file_value`). Each treats the parser's own refusal (`config.Invalid`, `config.ConfigError`,
`secretsrc._Failed`) as fine; any other exception, or one input taking over 10 s, is a finding. Their seed corpora
are `tests/fuzz/corpus/<harness>/`: add an input there when it reaches something new (a tree check seed's first line
names the document it replaces). `.github/workflows/fuzz.yml` runs each for 60 s every week and on Run workflow; it
isn't a pull request check, and `tests/run.sh` never collects the harnesses.

To run one locally (Linux x86_64 and CPython 3.12 to 3.14, which atheris has wheels for; a Debian 13 container will
do), in a venv:

```sh
python3 -m pip install --require-hashes -r tests/fuzz/requirements.txt
mkdir -p /tmp/corpus   # new inputs the run finds go here (kept between runs)
python3 tests/fuzz/fuzz_file_source.py -max_total_time=60 -timeout=10 /tmp/corpus tests/fuzz/corpus/file_source
python3 tests/fuzz/fuzz_file_source.py CRASH_FILE   # one input again, such as a finding's crash-… file
```

A finding fails the weekly job; its log has the traceback and the input, as Base64 (the job's last step prints it:
`base64 -d` it into CRASH_FILE). Fix the parser so it refuses that input with its own error, add the input to the
seed corpus, and add a test for it to the normal suite. A finding that might be security-relevant (a hang a tree
or a secret file can cause, say) goes through private vulnerability reporting ([SECURITY.md](SECURITY.md)), never an
issue, and a maintainer deletes its run's logs (public in this repository) once it's reported.

## Before you push (maintainers)

`tools/pre-push-site-data.sh` is a pre-push hook that scans the tree, the commits being pushed and the branch's name
against your own denylist (kept outside the repo, by default `~/.config/pvebakery/denylist`). Its header says how to
install it through `core.hooksPath`, so that a tool which rewrites `.git/hooks/pre-push` in every clone can't
silently replace it. A branch must be the checkout's `HEAD`. A release tag (below) passes when its commit is already
on the remote's default branch, and its name, tagger and message are scanned the same way. Its signature's base64 is
left out of the scan only when `git verify-tag` verifies it (an SSH key in your local `main`'s
`.github/allowed_signers`, so update your `main` first if your key was only just added, or a PGP key in your
keyring); a PGP signature's armour headers are still scanned. The hook refuses a tag whose
signature doesn't verify (showing `git verify-tag`'s own reason), a tag of a tag, and any tag pushed from a coding
agent's session. A PGP-signed tag that passes it is still no release: that takes an SSH signature (below).

## Releasing (maintainers)

Versions follow [semver](https://semver.org/): from 1.0 on, only a major version may break something. Semver promises
nothing for 0.x, so there the rule here, from 0.10.0 on, is that a minor version may and a patch version never does
(some earlier patch releases did: read each entry in `docs/config.md`'s "Upgrading" when coming from one). The version
number is the breaking-change signal, so there is no separate notice in the release notes. What a user has to do about
a breaking change goes in that same section.

Releases come only from `main`, and only the repository owner makes one: a signed version tag on `main`'s head,
then **Actions → Release → Run workflow** on `main` with that version. `.github/workflows/release.yml` does the
rest. A tag push on its own releases nothing.

0. Once, before the first release: a PR adding your signing key's public half to `.github/allowed_signers`
   (below). Until there's one, every tag is refused.
1. Merge a PR that sets `VERSION` to the new `X.Y.Z` (and adds its upgrade notes to `docs/config.md`). `VERSION`
   only changes here: between releases `main` keeps the last release's number, never a `0.0.0` or a `-dev` one.
2. On your own machine, tag `main`'s head (that merge, with nothing merged after it) with an SSH key listed in
   `.github/allowed_signers`, and push the tag:
   `git -c gpg.format=ssh -c user.signingkey=<your key> tag -s vX.Y.Z -m "pvebakery vX.Y.Z" <merge commit>`, then
   `git push origin vX.Y.Z`. Keep that key off GitHub, protected by a passphrase, and out of any ssh-agent an
   automated session (CI, a coding agent) can reach: a signature is the one thing a consumer checks that a stolen
   GitHub login alone can't make.
3. **Actions → Release → Run workflow**, branch `main`, version `vX.Y.Z`. The workflow refuses unless you started
   it, on `main`, and `tools/verify-release-tag.sh` passes (vX.Y.Z, made under that name, matching `VERSION`, signed
   by an allowed SSH key, on `main`'s first-parent history) with the tag on the commit the run is for. Then it runs
   the CI checks again on that commit and, if the tag is still the one it verified, publishes the tarball,
   `SHA256SUMS`, and a build provenance attestation of the tarball, attached as
   `pvebakery-vX.Y.Z.tar.gz.sigstore.json` (README.md, "Install", checks the sha256; docs/install.md, "Checking a
   release's provenance", the attestation). If `main` moved between the tag and the run, it refuses: tag the new
   head with a new version.

Fix a mistake with a new version, not by editing the release: with the repository's immutable releases setting on (it
should be), a published release's tag and files can't be changed, only its title and notes. Because a release is a Run
workflow on `main`, its provenance names `refs/heads/main` and this workflow, which the pinned `gh attestation verify`
in docs/install.md checks: a release made any other way (a workflow on a pushed branch, say) fails that check. A `v*`
tag ruleset blocking updates and deletions keeps a published tag where it is.

The release key is `pvebakery-release`, RSA-4096, listed in `.github/allowed_signers` (fingerprint
`SHA256:Pxa1CPH1BO9867s+PfOF3gPoFmeUNxD8B2t4WEyp0dg`); a tag signed by any other key is refused. It signs every
release after 0.18.0. The previous key, Ed25519, signed the releases up to 0.18.0 and is refused now:
docs/install.md, "Checking a release's tag", has both keys and the object IDs of the tags the old one signed.

Adding or replacing a key is a PR to `.github/allowed_signers` (`ssh-keygen`'s format: `<name> namespaces="git"
<public key>` per line), merged before the first tag it signs: an RSA key of at least 3072 bits
(`tests/test_release_tag.py` refuses any other). The site-data scan reports SSH key material and reads `main`'s
`tools/site-data-allow`, so a PR of its own puts the key there first: its base64 alone, without the key type, each `+`
written `\+` and any `=` at the end left off, as the scan's match stops before it. Once that's
merged, update your local `main`: the pre-push hook reads the list there. Consumers that check the signature keep their
own copy of the key, so tell them too.

## Licence of contributions

pvebakery is under the [Apache License 2.0](LICENSE). By contributing, you agree your contribution is licensed under
it (section 5); there's no separate contributor agreement. If you change an existing file, keep its notices and
note the change (section 4).
