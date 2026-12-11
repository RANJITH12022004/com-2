#!/usr/bin/env bash
# Ensure udisks2 is active for external FAT32/exFAT USB export mounts.
# Reversible: disable/remove kiosk-udisks2-ensure.service and this script.
set -uo pipefail
UNIT=udisks2.service
log() { echo "kiosk_ensure_udisks2: $*" >&2; }

if systemctl is-active --quiet "$UNIT" 2>/dev/null; then
  log "already active"
  exit 0
fi

log "starting $UNIT"
if [[ "$(id -u)" -eq 0 ]]; then
  systemctl start "$UNIT" 2>/dev/null || true
else
  sudo -n systemctl start "$UNIT" 2>/dev/null || true
fi

# D-Bus activation nudge (works as plugdev user even when systemctl start is denied)
udisksctl status >/dev/null 2>&1 || true

if systemctl is-active --quiet "$UNIT" 2>/dev/null; then
  log "ok active"
  exit 0
fi
log "ERROR $UNIT still inactive"
exit 1
