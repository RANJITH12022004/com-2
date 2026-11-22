#!/usr/bin/env bash
# Ensure kiosk scripts stay executable (survives folder replace / git checkout).
# PATH helpers are ALWAYS installed from the platform tree (/opt/kiosk), never from
# the active product APP_ROOT (LeakTest ships its own copies).
set -euo pipefail

PLATFORM_ROOT="/opt/kiosk"
APP_ROOT="${APP_ROOT:-$PLATFORM_ROOT}"

_chmod_tree() {
  local root="$1"
  [[ -d "$root" ]] || return 0
  chmod +x \
    "$root/run_kiosk_app.sh" \
    "$root/run_hardness_bridge.sh" \
    "$root/start_kiosk.sh" \
    "$root/scripts/"*.sh \
    "$root/scripts/mount-internal-usb" \
    "$root/scripts/make-production-image.sh" 2>/dev/null || true
}

_chmod_tree "$PLATFORM_ROOT"
if [[ "$APP_ROOT" != "$PLATFORM_ROOT" ]]; then
  _chmod_tree "$APP_ROOT"
fi

# Keep system PATH wrappers current when present. Failures as user rle are ignored.
if [ -d /usr/local/sbin ]; then
  if [ -x "$PLATFORM_ROOT/scripts/mount-internal-usb" ]; then
    install -m 0755 "$PLATFORM_ROOT/scripts/mount-internal-usb" /usr/local/sbin/mount-internal-usb 2>/dev/null || true
  fi
  if [ -x "$PLATFORM_ROOT/scripts/kiosk_run_project.sh" ]; then
    install -m 0755 "$PLATFORM_ROOT/scripts/kiosk_run_project.sh" /usr/local/sbin/run 2>/dev/null || true
  fi
  if [ -x "$PLATFORM_ROOT/scripts/kiosk_cli.sh" ]; then
    install -m 0755 "$PLATFORM_ROOT/scripts/kiosk_cli.sh" /usr/local/sbin/kiosk 2>/dev/null || true
  fi
fi
