#!/bin/sh
# pvebakery secret source: 1Password, through a service account. Reference wrapper (docs/secret-sources.md).
#
#   argv: [/usr/local/sbin/pvebakery-op, "{ref}"]       ref: op://<vault>/<item>/<field> (1Password's own form)
#
# Prints the field's current value exactly, with no newline added. Exit 75 when 1Password is unreachable,
# rate-limiting or failing on its side (judged from op's stderr: op exits 1 for everything); 1 for anything else.
# The service account's token is read from a root-only file, never from argv or pvebakery.yaml:
#   PVEBAKERY_OP_TOKEN_FILE  default /etc/pve/priv/pvebakery/sources/op-token
#   PVEBAKERY_OP_CLI         the op binary, default op (on PATH)
set -u
[ $# -eq 1 ] || { echo "usage: $0 op://<vault>/<item>/<field>" >&2; exit 1; }
token_file=${PVEBAKERY_OP_TOKEN_FILE:-/etc/pve/priv/pvebakery/sources/op-token}
op=${PVEBAKERY_OP_CLI:-op}

OP_SERVICE_ACCOUNT_TOKEN=$(cat -- "$token_file") || { echo "can't read the token file $token_file" >&2; exit 1; }
[ -n "$OP_SERVICE_ACCOUNT_TOKEN" ] || { echo "the token file $token_file is empty" >&2; exit 1; }
export OP_SERVICE_ACCOUNT_TOKEN

# op's stdout goes straight to ours (fd 3), so the value is never held in a variable or a file here; its stderr is
# kept to judge the failure. --cache=false: the current value, never a cached copy (the contract).
{ err=$("$op" --cache=false read --no-newline -- "$1" 2>&1 1>&3 3>&-); rc=$?; } 3>&1
[ "$rc" -eq 0 ] && exit 0
printf '%s\n' "$err" >&2
# Temporary: rate limits, timeouts, network errors and 1Password's own 5xx errors. A wrong guess changes nothing in
# the guest, but "try again" also skips the source's other refs for the rest of the run, so only a clear sign counts.
temporary='rate.?limit|too many requests|\(429\)|timed? ?out|deadline exceeded|connection (refused|reset)'
temporary="$temporary|no such host|network is unreachable|temporary failure in name resolution|unexpected EOF"
temporary="$temporary|\\(5[0-9][0-9]\\)|status:? 5[0-9][0-9]"
# The ref and quoted text are left out: op names the ref and quotes its vault and item names, in double or single
# quotes or none, and those mustn't sway it ("timeout-settings"). The ref is removed as literal text (awk's index,
# not a pattern), then anything in either kind of quotes; a single quote opens only after a non-letter, so the
# apostrophes of "couldn't" and "isn't" aren't read as a pair around the words between them.
if printf '%s\n' "$err" \
  | PVEBAKERY_OP_REF=$1 awk '{ r = ENVIRON["PVEBAKERY_OP_REF"]
      while (r != "" && (i = index($0, r)) > 0) $0 = substr($0, 1, i - 1) substr($0, i + length(r)); print }' \
  | sed -E "s/\"[^\"]*\"//g; s/(^|[^[:alnum:]])'[^']*'/\\1/g" | grep -qiE "$temporary"; then
  exit 75
fi
exit 1
