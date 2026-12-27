## What and why

<!-- What this changes, and the issue it fixes (Fixes #N) -->

## Checklist

- [ ] One change, with its tests and docs in the same pull request
- [ ] CI passes: shellcheck, Python compile and lint, `tests/run.sh`, `awstoe`, the site-data scan and zizmor
- [ ] `tools/scan-site-data.sh --history --allow tools/site-data-allow .` is clean, with your own
      denylist too (`tools/denylist.example`)
- [ ] No addresses, host or node names, keys, tokens or other personal details in the code, tests or this description
