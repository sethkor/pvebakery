#!/bin/sh
# stubpve's ssh where a test must not reach another node: every call fails as an unreachable host would.
echo "no ssh in tests: $*" >&2
exit 255
