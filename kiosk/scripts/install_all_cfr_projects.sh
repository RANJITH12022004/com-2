#!/usr/bin/env bash
# Install / refresh all non-Hardness CFR product trees on this image.
# Hardness lives at /opt/kiosk (platform root). Does not select a product.
#
#   sudo /opt/kiosk/scripts/install_all_cfr_projects.sh
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
log() { echo "install-all-cfr: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "run as root: sudo $0"

for script in \
  install_leaktest_project.sh \
  install_friability_project.sh \
  install_tapdensity_project.sh \
  install_rss_project.sh \
  install_dtcfr_project.sh \
  install_dissolution_project.sh
do
  path="$PLATFORM_ROOT/scripts/$script"
  [[ -x "$path" || -f "$path" ]] || die "missing $path"
  log "running $script"
  /bin/bash "$path"
done

if [[ -f "$PLATFORM_ROOT/config/projects.conf" ]]; then
  install -m 0644 "$PLATFORM_ROOT/config/projects.conf" /etc/kiosk/projects.conf
  log "installed /etc/kiosk/projects.conf"
fi

log "done. Select a product with: sudo run hardness CFR | leaktest cfr | friability cfr | tapdensity cfr | rss cfr | dtcfr | dissolution cfr"
