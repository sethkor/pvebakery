#!/bin/bash
# The rocky-updateinfo CVE scan (parentdefs.SCANNERS; integrity.UPDATEINFO_SCAN reads this file and runs it in the
# test instance, which is thrown away): the security advisories the image's installed packages lack, as the image's
# own dnf reads them from its repositories' updateinfo, one line per CVE they fix. For a distribution with no OVAL
# for its release (Rocky Linux 10). Prints
#   updateinfo <n>                                    every security advisory line dnf knows (installed or not)
#   <reference> <Severity>/Sec. <package NEVRA>        dnf's own lines, one per reference (a CVE, or the advisory's
#                                                     own and other ids) and package the image lacks
#   end
# integrity.parse_updateinfo_scan counts them, and refuses fewer than its minimum known advisories (dnf read no
# updateinfo: never counted as a clean image). C locale: dnf's labels untranslated. ASCII only: the guest agent
# refuses anything else.
set -euo pipefail
export LC_ALL=C
cloud-init status --wait >/dev/null 2>&1 || true   # a VM's first boot may still be running dnf (none in a container)
known=$(dnf -q --refresh updateinfo list --all --security)
echo "updateinfo $(printf '%s\n' "$known" | grep -c . || true)"
dnf -q updateinfo list --security --with-cve
echo end
