#!/usr/bin/env bash
# stubpve's client (Stub.serve): stands in for one of the Python stubs in a process the test can't patch (a shell
# script the code runs). Sends its name and arguments to the test process over loopback TCP, which runs the stub there
# and answers with its exit code, stdout and stderr, NUL-separated. No stdin is sent: the served stubs never read it.
exec 3<>"/dev/tcp/127.0.0.1/$(<"$STUBPVE/server-port")" || exit 99
printf '%s\0' "$#" "${0##*/}" "$@" >&3
IFS= read -r -d '' rc <&3 && IFS= read -r -d '' out <&3 && IFS= read -r -d '' err <&3 || exit 99
printf %s "$out"
printf %s "$err" >&2
exit "$rc"
