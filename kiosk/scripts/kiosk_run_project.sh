#!/usr/bin/env bash
# Select and persist the active CFR product on this image.
#   sudo run hardness CFR
#   sudo run leaktest cfr
#   sudo run                 # status
# Installed to /usr/local/sbin/run
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
REGISTRY="${KIOSK_PROJECTS_CONF:-$PLATFORM_ROOT/config/projects.conf}"
PROFILES_DIR="${KIOSK_PROFILES_DIR:-$PLATFORM_ROOT/config/projects}"
ACTIVE_ENV="${KIOSK_ACTIVE_ENV:-/etc/kiosk/active.env}"
ETC_REGISTRY="/etc/kiosk/projects.conf"
PRE_START_PORT="${PLATFORM_ROOT}/scripts/kiosk_pre_start_port.sh"

usage() {
  cat <<'EOF'
Usage:
  sudo run hardness CFR
  sudo run leaktest cfr
  sudo run friability cfr
  sudo run tapdensity cfr
  sudo run rss cfr
  sudo run dtcfr
  sudo run dissolution cfr
  sudo run                  # print active project or unprovisioned

Aliases:
  hardness CFR, hardness, harness CFR
  leaktest cfr, leaktest
  friability cfr, friability, friablity
  tapdensity cfr, tap density, tapdensity
  rss cfr, rss, seiveshaker, sieve shaker
  dtcfr, dt cfr, disintegration
  dissolution cfr, dissolution, disolution, autosampler

Spoken "sudo mount USB internal" is:  sudo mount-internal-usb
EOF
}

log() { echo "kiosk-run: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

_normalize() {
  printf '%s' "$*" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9]/ /g' | tr -s ' ' | sed 's/^ //;s/ $//'
}

_require_root() {
  [[ "$(id -u)" -eq 0 ]] || die "run as root: sudo run hardness CFR"
}

_status() {
  if [[ ! -f "$ACTIVE_ENV" ]]; then
    echo "unprovisioned"
    echo "No project selected. First-boot commands:"
    echo "  sudo mount-internal-usb"
    echo "  sudo run hardness CFR"
    echo "  sudo run leaktest cfr"
    echo "  sudo run friability cfr"
    echo "  sudo run tapdensity cfr"
    echo "  sudo run rss cfr"
    echo "  sudo run dtcfr"
    echo "  sudo run dissolution cfr"
    return 0
  fi
  # shellcheck disable=SC1090
  source "$ACTIVE_ENV"
  local name="" health=""
  if [[ -n "${APP_ROOT:-}" && -f "$APP_ROOT/desktop_app_name" ]]; then
    name="$(tr -d '\r\n' < "$APP_ROOT/desktop_app_name")"
  fi
  health="$(curl -sf --connect-timeout 1 --max-time 2 http://127.0.0.1:5000/api/health 2>/dev/null || true)"
  echo "active_project=${KIOSK_PROJECT:-unknown}"
  echo "label=${KIOSK_PROJECT_LABEL:-}"
  echo "app_root=${APP_ROOT:-}"
  echo "desktop_app_name=${name}"
  echo "storage_dir=${STORAGE_DIR:-}"
  if [[ -n "$health" ]]; then
    echo "health=${health}"
  else
    echo "health=unavailable"
  fi
}

_lookup() {
  local needle="$1" line id state aliases alias nalias
  [[ -f "$REGISTRY" ]] || die "missing registry $REGISTRY"
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" || "$line" == \#* ]] && continue
    IFS='|' read -r id state aliases <<<"$line"
    [[ -n "$id" ]] || continue
    nalias="$(_normalize "$id")"
    if [[ "$needle" == "$nalias" ]]; then
      printf '%s|%s\n' "$id" "$state"
      return 0
    fi
    IFS=',' read -ra parts <<<"$aliases"
    for alias in "${parts[@]}"; do
      nalias="$(_normalize "$alias")"
      [[ -n "$nalias" ]] || continue
      if [[ "$needle" == "$nalias" ]]; then
        printf '%s|%s\n' "$id" "$state"
        return 0
      fi
    done
  done < "$REGISTRY"
  return 1
}

_write_active_env() {
  local profile="$1" tmp
  mkdir -p /etc/kiosk
  tmp="$(mktemp /etc/kiosk/active.env.tmp.XXXXXX)"
  cp "$profile" "$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$ACTIVE_ENV"
  if [[ -f "$REGISTRY" ]]; then
    cp "$REGISTRY" "$ETC_REGISTRY"
    chmod 644 "$ETC_REGISTRY"
  fi
}

_mask_tty1() {
  systemctl stop getty@tty1.service 2>/dev/null || true
  systemctl mask getty@tty1.service 2>/dev/null || true
}

_ensure_tty3() {
  local dropin="/etc/systemd/system/getty@tty3.service.d"
  mkdir -p "$dropin"
  if [[ -f "$PLATFORM_ROOT/config/getty-autologin.conf" ]]; then
    install -m 0644 "$PLATFORM_ROOT/config/getty-autologin.conf" "$dropin/autologin.conf"
  fi
  systemctl unmask getty@tty3.service 2>/dev/null || true
  systemctl enable getty@tty3.service 2>/dev/null || true
  systemctl start getty@tty3.service 2>/dev/null || true
}

_stop_stack() {
  log "stopping kiosk-watchdog.timer, kiosk-display, kiosk-bridge"
  systemctl stop kiosk-watchdog.timer 2>/dev/null || true
  systemctl stop kiosk-display.service 2>/dev/null || true
  systemctl stop kiosk-bridge.service 2>/dev/null || true
  if [[ -x "$PRE_START_PORT" ]]; then
    /bin/bash "$PRE_START_PORT" || true
  fi
}

_wait_health() {
  local url="${KIOSK_URL:-http://127.0.0.1:5000/}"
  url="${url%/}"
  local i body
  for i in $(seq 1 60); do
    if curl -sf --connect-timeout 1 --max-time 2 "${url}/" >/dev/null 2>&1 \
      && body="$(curl -sf --connect-timeout 1 --max-time 2 "${url}/api/health" 2>/dev/null)"; then
      printf '%s' "$body"
      return 0
    fi
    sleep 1
  done
  return 1
}

_ensure_storage_dirs() {
  local storage="$1" reports="$2" audit="$3"
  local usb="${INTERNAL_USB_PATH:-/media/usb_internal}"
  if mountpoint -q "$usb" 2>/dev/null; then
    mkdir -p "$storage" "$reports" "$audit" \
      "$usb/storage" "$usb/reports" "$usb/db" \
      "$usb/leaktest/storage" "$usb/leaktest/reports" "$usb/leaktest/db" \
      "$usb/friability/storage" "$usb/friability/reports" "$usb/friability/db" \
      "$usb/tapdensity/storage" "$usb/tapdensity/reports" "$usb/tapdensity/db" \
      "$usb/rss/storage" "$usb/rss/reports" "$usb/rss/db" \
      "$usb/dtcfr/storage" "$usb/dtcfr/reports" "$usb/dtcfr/db" \
      "$usb/dissolution/storage" "$usb/dissolution/reports" "$usb/dissolution/db" \
      2>/dev/null || true
    chown -R rle:rle "$storage" "$reports" "$audit" 2>/dev/null || true
  fi
}

# --- main ---
if [[ $# -eq 0 || "${1:-}" == "--status" || "${1:-}" == "status" ]]; then
  _status
  exit 0
fi
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

_require_root

needle="$(_normalize "$*")"
[[ -n "$needle" ]] || die "missing project name"

lookup="$(_lookup "$needle" || true)"
if [[ -z "$lookup" ]]; then
  log "unknown project: $*"
  usage >&2
  exit 1
fi
id="${lookup%%|*}"
state="${lookup#*|}"

if [[ "$state" == "reserved" ]]; then
  die "$id is not installed on this image. Installed projects: hardness CFR, leaktest cfr, friability cfr, tapdensity cfr, rss cfr, dtcfr, dissolution cfr."
fi

profile="$PROFILES_DIR/${id}.env"
[[ -f "$profile" ]] || die "missing profile $profile"

# shellcheck disable=SC1090
source "$profile"

if [[ "${KIOSK_RESERVED:-0}" == "1" ]]; then
  die "${KIOSK_PROJECT_LABEL:-$id} is not installed on this image."
fi

[[ -d "${APP_ROOT:-}" ]] || die "project tree missing: ${APP_ROOT:-}"
[[ -x "${PYTHON:-}" ]] || die "project python missing: ${PYTHON:-} (install the product venv first)"
[[ -f "$APP_ROOT/run_kiosk_app.sh" ]] || die "missing $APP_ROOT/run_kiosk_app.sh"
[[ -f "$APP_ROOT/bridge.py" ]] || die "missing $APP_ROOT/bridge.py"

usb="${INTERNAL_USB_PATH:-/media/usb_internal}"
if ! mountpoint -q "$usb" 2>/dev/null; then
  log "WARN $usb is not mounted. Run: sudo mount-internal-usb"
  log "continuing; API may run without USB storage"
else
  _ensure_storage_dirs "$STORAGE_DIR" "$REPORTS_DIR" "$AUDIT_DB_DIR"
fi

prev=""
if [[ -f "$ACTIVE_ENV" ]]; then
  # shellcheck disable=SC1090
  source "$ACTIVE_ENV"
  prev="${KIOSK_PROJECT:-}"
fi
# Re-source the target profile (previous source overwrote vars).
# shellcheck disable=SC1090
source "$profile"

if [[ -n "$prev" && "$prev" != "$id" ]]; then
  log "switching ${prev} -> ${id}"
  log "this stops the running UI, Flask on port 5000, and releases /dev/serial0"
elif [[ "$prev" == "$id" ]]; then
  log "re-applying ${KIOSK_PROJECT_LABEL:-$id}"
else
  log "selecting ${KIOSK_PROJECT_LABEL:-$id} (first selection on this image)"
fi

_stop_stack
_write_active_env "$profile"
# Re-source written file for wait URL.
# shellcheck disable=SC1090
source "$ACTIVE_ENV"

_ensure_tty3
_mask_tty1

systemctl daemon-reload
systemctl enable kiosk-bridge.service kiosk-display.service kiosk-watchdog.timer kiosk-internal-usb-mount.service
systemctl reset-failed kiosk-bridge.service kiosk-display.service 2>/dev/null || true
systemctl start kiosk-bridge.service
systemctl start kiosk-display.service
systemctl start kiosk-watchdog.timer

name=""
if [[ -f "$APP_ROOT/desktop_app_name" ]]; then
  name="$(tr -d '\r\n' < "$APP_ROOT/desktop_app_name")"
fi

health="$(_wait_health || true)"
if [[ -z "$health" ]]; then
  die "API did not become ready on ${KIOSK_URL:-http://127.0.0.1:5000/}. Check journalctl -u kiosk-bridge.service and /home/rle/kiosk_bridge.log"
fi

echo "active_project=${id}"
echo "label=${KIOSK_PROJECT_LABEL:-$id}"
echo "desktop_app_name=${name}"
echo "app_root=${APP_ROOT}"
echo "storage_dir=${STORAGE_DIR}"
echo "health=${health}"
log "project ${KIOSK_PROJECT_LABEL:-$id} is running"
exit 0
