#!/usr/bin/env bash
# Reset a mounted image rootfs so a flashed SD boots to the terminal.
# Live machine:  sudo /opt/kiosk/scripts/kiosk_unprovision_rootfs.sh --check
# Image build:   /opt/kiosk/scripts/kiosk_unprovision_rootfs.sh /mnt/img-root
# Dry-run:       /opt/kiosk/scripts/kiosk_unprovision_rootfs.sh --dry-run /mnt/img-root
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
DRY_RUN=0
CHECK_ONLY=0
ROOTFS=""

log() { echo "kiosk-unprovision: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

usage() {
  cat <<'EOF'
Usage:
  kiosk_unprovision_rootfs.sh --check
  kiosk_unprovision_rootfs.sh [--dry-run] ROOTFS_MOUNT

--check     Verify live-system files required in a production image (no changes).
--dry-run   Print actions against ROOTFS_MOUNT; do not modify.
ROOTFS_MOUNT
            Mounted image root (e.g. loop p2). Deletes /etc/kiosk/active.env,
            unmasks getty@tty1, restores autologin.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --check) CHECK_ONLY=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --) shift; break ;;
    -*) die "unknown option $1" ;;
    *)
      [[ -z "$ROOTFS" ]] || die "unexpected argument $1"
      ROOTFS="$1"
      shift
      ;;
  esac
done

_exists() { [[ -e "$1" ]]; }
_run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN $*"
    return 0
  fi
  "$@"
}

_check_tree() {
  local root="${1:-}"
  local missing=0
  local paths=(
    "${root}/opt/kiosk/scripts/kiosk_run_project.sh"
    "${root}/opt/kiosk/scripts/run_active_app.sh"
    "${root}/opt/kiosk/config/projects.conf"
    "${root}/opt/kiosk/config/projects/hardness.env"
    "${root}/opt/kiosk/config/projects/leaktest.env"
    "${root}/opt/kiosk/config/projects/friability.env"
    "${root}/opt/kiosk/config/projects/tapdensity.env"
    "${root}/opt/kiosk/config/projects/rss.env"
    "${root}/opt/kiosk/config/projects/dtcfr.env"
    "${root}/opt/kiosk/config/projects/dissolution.env"
    "${root}/opt/leaktest/venv/bin/python3"
    "${root}/opt/leaktest/bridge.py"
    "${root}/opt/leaktest/run_kiosk_app.sh"
    "${root}/opt/friability/venv/bin/python3"
    "${root}/opt/friability/bridge.py"
    "${root}/opt/friability/run_kiosk_app.sh"
    "${root}/opt/tapdensity/venv/bin/python3"
    "${root}/opt/tapdensity/bridge.py"
    "${root}/opt/tapdensity/run_kiosk_app.sh"
    "${root}/opt/rss/venv/bin/python3"
    "${root}/opt/rss/bridge.py"
    "${root}/opt/rss/run_kiosk_app.sh"
    "${root}/opt/dtcfr/venv/bin/python3"
    "${root}/opt/dtcfr/bridge.py"
    "${root}/opt/dtcfr/run_kiosk_app.sh"
    "${root}/opt/dissolution/venv/bin/python3"
    "${root}/opt/dissolution/bridge.py"
    "${root}/opt/dissolution/run_kiosk_app.sh"
  )
  local p
  for p in "${paths[@]}"; do
    if [[ ! -e "$p" ]]; then
      log "MISSING $p"
      missing=1
    else
      log "ok $p"
    fi
  done
  local run_helper="${root}/usr/local/sbin/run"
  if [[ ! -x "$run_helper" && ! -f "${root}/opt/kiosk/scripts/kiosk_run_project.sh" ]]; then
    log "MISSING $run_helper"
    missing=1
  elif [[ -e "$run_helper" ]]; then
    log "ok $run_helper"
  else
    log "WARN $run_helper not installed yet (install_kiosk_system.sh copies it)"
  fi
  return "$missing"
}

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  log "checking live system"
  _check_tree "" || die "live system is missing files required on the production image"
  log "live check passed"
  exit 0
fi

[[ -n "$ROOTFS" ]] || die "ROOTFS_MOUNT required (or --check)"
[[ -d "$ROOTFS" ]] || die "not a directory: $ROOTFS"
[[ -d "$ROOTFS/etc" && -d "$ROOTFS/opt" ]] || die "$ROOTFS does not look like a rootfs"

log "checking image root $ROOTFS"
_check_tree "$ROOTFS" || die "image root is missing required product trees — refusing to ship"

# Remove selected project so first boot is a terminal.
if [[ -e "$ROOTFS/etc/kiosk/active.env" ]]; then
  _run rm -f "$ROOTFS/etc/kiosk/active.env"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    log "removed $ROOTFS/etc/kiosk/active.env"
  fi
else
  log "active.env already absent"
fi

# Unmask getty@tty1 (mask is a symlink to /dev/null).
getty_mask="$ROOTFS/etc/systemd/system/getty@tty1.service"
if [[ -L "$getty_mask" ]]; then
  target="$(readlink "$getty_mask")"
  if [[ "$target" == "/dev/null" ]]; then
    _run rm -f "$getty_mask"
    log "unmasked getty@tty1.service"
  fi
fi

dropin="$ROOTFS/etc/systemd/system/getty@tty1.service.d"
_run mkdir -p "$dropin"
if [[ -f "$dropin/autologin.conf.disabled" && ! -f "$dropin/autologin.conf" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN mv $dropin/autologin.conf.disabled -> autologin.conf"
  else
    mv "$dropin/autologin.conf.disabled" "$dropin/autologin.conf"
  fi
fi
src_autologin="$ROOTFS/opt/kiosk/config/getty-autologin.conf"
if [[ -f "$src_autologin" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN install autologin.conf"
  else
    install -m 0644 "$src_autologin" "$dropin/autologin.conf"
  fi
elif [[ ! -f "$dropin/autologin.conf" ]]; then
  die "no getty autologin template in image"
fi

# tty3 operator console autologin
dropin3="$ROOTFS/etc/systemd/system/getty@tty3.service.d"
_run mkdir -p "$dropin3"
if [[ -f "$src_autologin" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN install tty3 autologin.conf"
  else
    install -m 0644 "$src_autologin" "$dropin3/autologin.conf"
  fi
fi

# Ensure PATH helpers exist in the image.
_run mkdir -p "$ROOTFS/usr/local/sbin"
if [[ -f "$ROOTFS/opt/kiosk/scripts/kiosk_run_project.sh" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN install /usr/local/sbin/run"
  else
    install -m 0755 "$ROOTFS/opt/kiosk/scripts/kiosk_run_project.sh" "$ROOTFS/usr/local/sbin/run"
    install -m 0755 "$ROOTFS/opt/kiosk/scripts/kiosk_cli.sh" "$ROOTFS/usr/local/sbin/kiosk"
    install -m 0755 "$ROOTFS/opt/kiosk/scripts/mount-internal-usb" "$ROOTFS/usr/local/sbin/mount-internal-usb"
  fi
fi

log "image root is unprovisioned"
exit 0
