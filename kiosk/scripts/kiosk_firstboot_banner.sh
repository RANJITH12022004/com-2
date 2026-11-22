#!/usr/bin/env bash
# Printed from ~/.bash_profile on tty1 (first boot) and tty3 (operator console).
set -uo pipefail

ACTIVE_ENV="${KIOSK_ACTIVE_ENV:-/etc/kiosk/active.env}"

# Non-interactive (scp/sftp) — stay quiet.
case "${-}" in
  *i*) ;;
  *) [[ -t 1 ]] || exit 0 ;;
esac

_norm_tty() {
  local t
  t="$(tty 2>/dev/null || true)"
  printf '%s' "$t"
}

if [[ ! -f "$ACTIVE_ENV" ]]; then
  cat <<'EOF'

CFR kiosk — no project selected (first boot).
This image can run hardness CFR, leaktest cfr, friability cfr,
tapdensity cfr, rss cfr, dtcfr, or dissolution cfr on this SD card.

  1. sudo mount-internal-usb
  2. sudo run hardness CFR
     or: sudo run leaktest cfr
     or: sudo run friability cfr
     or: sudo run tapdensity cfr
     or: sudo run rss cfr
     or: sudo run dtcfr
     or: sudo run dissolution cfr

ESP firmware is not interchangeable. Flash the MCU that matches the
project you start. Switching the OS does not flash the instrument.

EOF
  exit 0
fi

# Provisioned: keep tty1 quiet (display owns it). On tty3, show how to switch.
tty_dev="$(_norm_tty)"
if [[ "$tty_dev" == /dev/tty3 || "$tty_dev" == /dev/ttyAMA* || "$tty_dev" == /dev/ssh* || -z "${DISPLAY:-}" ]]; then
  # shellcheck disable=SC1090
  source "$ACTIVE_ENV" 2>/dev/null || true
  label="${KIOSK_PROJECT_LABEL:-${KIOSK_PROJECT:-unknown}}"
  echo "CFR kiosk active project: ${label}. Status: sudo kiosk status. Switch: sudo run hardness CFR | leaktest cfr | friability cfr | tapdensity cfr | rss cfr | dtcfr | dissolution cfr"
fi
exit 0
