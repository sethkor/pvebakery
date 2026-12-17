#!/bin/bash
# The alpine-secdb CVE scan (parentdefs.SCANNERS; integrity.APK_SCAN reads this file and runs it in the test
# instance, which is thrown away): the image's release and every package it has installed, with its version and its
# origin (the aport it was built from, as Alpine's secdb is keyed), from apk's installed database
# (/lib/apk/db/installed: each package's record of `P:` name, `V:` version and `o:` origin, a blank line between
# records; a package with no origin is its own). Prints
#   alpine <release>                  /etc/alpine-release (3.25.1)
#   <name> <version> <origin>         one per installed package
#   end <n>                           the number of package lines
# integrity.parse_apk_scan matches them against that release's secdb; fewer than its minimum is never counted as a
# clean image. ASCII only: the guest agent refuses anything else.
set -euo pipefail
export LC_ALL=C
echo "alpine $(cat /etc/alpine-release)"
pkgs=$(awk 'function out() { if (p != "") print p, v, (o == "" ? p : o); p = ""; v = ""; o = "" }
  /^P:/ { p = substr($0, 3) }
  /^V:/ { v = substr($0, 3) }
  /^o:/ { o = substr($0, 3) }
  /^$/ { out() }
  END { out() }' /lib/apk/db/installed)
printf '%s\n' "$pkgs"
echo "end $(printf '%s\n' "$pkgs" | grep -c . || true)"
