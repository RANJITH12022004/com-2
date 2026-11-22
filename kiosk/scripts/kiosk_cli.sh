#!/usr/bin/env bash
# Operator dispatcher: sudo kiosk <command>
#   sudo kiosk status
#   sudo kiosk run hardness CFR
#   sudo kiosk mount usb internal
# Never shadows /bin/mount.
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
RUN_SCRIPT="${RUN_SCRIPT:-$PLATFORM_ROOT/scripts/kiosk_run_project.sh}"
MOUNT_CMD="${MOUNT_CMD:-/usr/local/sbin/mount-internal-usb}"
if [[ ! -x "$MOUNT_CMD" && -x "$PLATFORM_ROOT/scripts/mount-internal-usb" ]]; then
  MOUNT_CMD="$PLATFORM_ROOT/scripts/mount-internal-usb"
fi

usage() {
  cat <<'EOF'
Usage:
  sudo kiosk status
  sudo kiosk run hardness CFR
  sudo kiosk run leaktest cfr
  sudo kiosk mount usb internal [PARTITION]

Spoken "sudo mount USB internal" is:  sudo mount-internal-usb
(Do not run "sudo mount USB internal" — that invokes /bin/mount.)
EOF
}

cmd="${1:-status}"
shift || true

case "$cmd" in
  -h|--help|help)
    usage
    exit 0
    ;;
  status)
    exec /bin/bash "$RUN_SCRIPT" --status
    ;;
  run)
    exec /bin/bash "$RUN_SCRIPT" "$@"
    ;;
  mount|mount-usb|mount-internal-usb)
    while [[ $# -gt 0 ]]; do
      t="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
      case "$t" in
        usb|internal|usb-internal|internal-usb) shift ;;
        *) break ;;
      esac
    done
    exec "$MOUNT_CMD" "$@"
    ;;
  *)
    echo "kiosk: unknown command: $cmd" >&2
    usage >&2
    exit 1
    ;;
esac
