#!/usr/bin/env bash
# Shared internal USB harden/repair for Hardness + Leak Test (common on this machine).
# Survives dirty power-off: remount-ro heal, fsck, errors=continue, SD safety promote.
# Safe to run repeatedly (boot, ExecStartPre, watchdog). Prefer root; uses sudo -n otherwise.
# Never formats. Never wipes user data. Never replaces a non-empty USB file from SD.
set -u

INTERNAL_USB_PATH="${INTERNAL_USB_PATH:-/media/usb_internal}"
PART="${INTERNAL_USB_PARTITION:-/dev/sda1}"
APP_ROOT="${APP_ROOT:-/opt/kiosk}"
LOG_TAG="kiosk_repair_internal_usb"
# errors=continue: one bad FAT cluster must not lock the whole stick read-only.
# flush: shorter dirty window after power loss.
MOUNT_OPTS="rw,uid=1000,gid=1000,dmask=0022,fmask=0133,flush,errors=continue"

_log() { echo "${LOG_TAG}: $*" >&2; }

_run_root() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  else
    sudo -n "$@"
  fi
}

_is_safe_usb_part() {
  local p="$1" pk
  [ -b "$p" ] || return 1
  case "$p" in
    /dev/mmcblk*|/dev/zram*|/dev/loop*|/dev/ram*) return 1 ;;
  esac
  if findmnt -n -o SOURCE / 2>/dev/null | grep -qx "$p"; then
    return 1
  fi
  pk="$(lsblk -no PKNAME "$p" 2>/dev/null | head -n1 || true)"
  case "$pk" in
    mmcblk*|zram*|loop*) return 1 ;;
  esac
  return 0
}

_resolve_part() {
  local src uuid uuid_dev
  if mountpoint -q "$INTERNAL_USB_PATH" 2>/dev/null; then
    src="$(findmnt -n -o SOURCE --target "$INTERNAL_USB_PATH" 2>/dev/null || true)"
    if _is_safe_usb_part "$src"; then
      PART="$src"
      return 0
    fi
  fi
  # Prefer live UUID from env / fstab-style list; never trust a stale hardcoded UUID alone.
  for uuid in ${INTERNAL_USB_UUIDS//,/ } ${INTERNAL_USB_UUID:-}; do
    [ -n "$uuid" ] || continue
    if command -v blkid >/dev/null 2>&1; then
      uuid_dev="$(blkid -U "$uuid" 2>/dev/null || true)"
      if _is_safe_usb_part "$uuid_dev"; then
        PART="$uuid_dev"
        return 0
      fi
    fi
    if [ -b "/dev/disk/by-uuid/$uuid" ]; then
      PART="$(readlink -f "/dev/disk/by-uuid/$uuid" 2>/dev/null || true)"
      if _is_safe_usb_part "$PART"; then
        return 0
      fi
    fi
  done
  if _is_safe_usb_part "$PART"; then
    return 0
  fi
  if _is_safe_usb_part /dev/sda1; then
    PART=/dev/sda1
    return 0
  fi
  return 1
}

_is_mounted() {
  mountpoint -q "$INTERNAL_USB_PATH" 2>/dev/null
}

_mount_flag_is_ro() {
  local opt
  local IFS=','
  # shellcheck disable=SC2086
  set -- $1
  for opt in "$@"; do
    [ "$opt" = "ro" ] && return 0
  done
  return 1
}

_opts_lock_on_error() {
  local opts
  _is_mounted || return 1
  opts="$(findmnt -n -o OPTIONS --target "$INTERNAL_USB_PATH" 2>/dev/null || true)"
  case "$opts" in
    *errors=remount-ro*) return 0 ;;
  esac
  return 1
}

_is_rw() {
  local opts probe
  if ! _is_mounted; then
    return 1
  fi
  opts="$(findmnt -n -o OPTIONS --target "$INTERNAL_USB_PATH" 2>/dev/null || true)"
  if _mount_flag_is_ro "$opts"; then
    return 1
  fi
  probe="${INTERNAL_USB_PATH}/.kiosk_write_probe"
  if touch "$probe" 2>/dev/null; then
    rm -f "$probe" 2>/dev/null || true
    return 0
  fi
  return 1
}

_try_remount_rw() {
  local err
  if ! _is_mounted; then
    return 1
  fi
  if [[ "$(id -u)" -eq 0 ]]; then
    err="$(mount -o "remount,${MOUNT_OPTS}" "$INTERNAL_USB_PATH" 2>&1)" || _log "remount rw failed: ${err}"
  else
    err="$(sudo -n mount -o "remount,${MOUNT_OPTS}" "$INTERNAL_USB_PATH" 2>&1)" || _log "remount rw failed: ${err}"
  fi
  _is_rw
}

_part_is_mounted() {
  findmnt -n -S "$PART" >/dev/null 2>&1
}

# Never lazy-unmount before fsck. A lazy unmount still holds the filesystem.
_umount_usb() {
  local i
  sync || true
  if ! _is_mounted && ! _part_is_mounted; then
    return 0
  fi
  for i in 1 2 3 4 5; do
    if _is_mounted; then
      _run_root umount "$INTERNAL_USB_PATH" 2>/dev/null || true
    fi
    if _part_is_mounted; then
      _run_root umount "$PART" 2>/dev/null || true
    fi
    if ! _is_mounted && ! _part_is_mounted; then
      return 0
    fi
    sleep 0.4
  done
  _log "USB still busy — leaving data in place, not checking the filesystem while mounted"
  fuser -vm "$INTERNAL_USB_PATH" >&2 || true
  return 1
}

_fsck_part() {
  if ! command -v fsck.vfat >/dev/null 2>&1; then
    _log "fsck.vfat not found; skipping repair"
    return 1
  fi
  if ! _is_safe_usb_part "$PART"; then
    _log "refusing fsck on unsafe/non-USB partition: ${PART:-empty}"
    return 1
  fi
  if _is_mounted || _part_is_mounted; then
    _log "refusing fsck while $PART is mounted"
    return 1
  fi
  _log "running fsck.vfat -a -w on $PART (repair only, no format)"
  _run_root fsck.vfat -a -w "$PART"
  local rc=$?
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ]; then
    _log "fsck completed (rc=$rc)"
    return 0
  fi
  _log "fsck reported rc=$rc (continuing to remount attempt)"
  return 0
}

_mount_usb() {
  local err
  mkdir -p "$INTERNAL_USB_PATH"
  if _is_mounted; then
    return 0
  fi
  if [ -b "$PART" ]; then
    if [[ "$(id -u)" -eq 0 ]]; then
      if err="$(mount -t vfat -o "$MOUNT_OPTS" "$PART" "$INTERNAL_USB_PATH" 2>&1)"; then
        return 0
      fi
    else
      if err="$(sudo -n mount -t vfat -o "$MOUNT_OPTS" "$PART" "$INTERNAL_USB_PATH" 2>&1)"; then
        return 0
      fi
    fi
    _log "mount $PART failed: ${err}"
  fi
  if [[ "$(id -u)" -eq 0 ]]; then
    if err="$(mount "$INTERNAL_USB_PATH" 2>&1)"; then
      return 0
    fi
  else
    if err="$(sudo -n mount "$INTERNAL_USB_PATH" 2>&1)"; then
      return 0
    fi
  fi
  _log "mount $INTERNAL_USB_PATH failed: ${err}"
  return 1
}

# Stop future boots from locking the stick read-only. Does not touch other fstab rows.
_harden_fstab() {
  local fstab="/etc/fstab" line
  [ -f "$fstab" ] || return 0
  line="$(grep -E "[[:space:]]${INTERNAL_USB_PATH}[[:space:]]" "$fstab" | head -n1 || true)"
  [ -n "$line" ] || return 0
  case "$line" in
    *errors=remount-ro*) ;;
    *)
      # Still ensure flush is present when already continue.
      if ! echo "$line" | grep -q 'flush'; then
        :
      else
        return 0
      fi
      ;;
  esac
  if [[ "$(id -u)" -ne 0 ]]; then
    # Non-root: try sudo once; if denied, skip (boot service runs as root).
    if ! sudo -n true 2>/dev/null; then
      return 0
    fi
  fi
  _run_root cp "$fstab" "/etc/fstab.bak.kiosk-usb-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
  if echo "$line" | grep -q 'errors=remount-ro'; then
    _run_root sed -i "\|[[:space:]]${INTERNAL_USB_PATH}[[:space:]]|s/errors=remount-ro/errors=continue/" "$fstab"
  fi
  if ! grep -E "[[:space:]]${INTERNAL_USB_PATH}[[:space:]]" "$fstab" | grep -q 'flush'; then
    _run_root sed -i "\|[[:space:]]${INTERNAL_USB_PATH}[[:space:]]|s/errors=continue/flush,errors=continue/" "$fstab"
  fi
  _log "fstab updated so a FAT error does not lock $INTERNAL_USB_PATH read-only"
}

_ensure_dirs() {
  mkdir -p \
    "${INTERNAL_USB_PATH}/storage" \
    "${INTERNAL_USB_PATH}/reports" \
    "${INTERNAL_USB_PATH}/db" \
    "${INTERNAL_USB_PATH}/leaktest/storage" \
    "${INTERNAL_USB_PATH}/leaktest/reports" \
    "${INTERNAL_USB_PATH}/leaktest/db" \
    "${INTERNAL_USB_PATH}/friability/storage" \
    "${INTERNAL_USB_PATH}/friability/reports" \
    "${INTERNAL_USB_PATH}/friability/db" \
    "${INTERNAL_USB_PATH}/tapdensity/storage" \
    "${INTERNAL_USB_PATH}/tapdensity/reports" \
    "${INTERNAL_USB_PATH}/tapdensity/db" \
    "${INTERNAL_USB_PATH}/rss/storage" \
    "${INTERNAL_USB_PATH}/rss/reports" \
    "${INTERNAL_USB_PATH}/rss/db" \
    "${INTERNAL_USB_PATH}/dtcfr/storage" \
    "${INTERNAL_USB_PATH}/dtcfr/reports" \
    "${INTERNAL_USB_PATH}/dtcfr/db" \
    "${INTERNAL_USB_PATH}/dissolution/storage" \
    "${INTERNAL_USB_PATH}/dissolution/reports" \
    "${INTERNAL_USB_PATH}/dissolution/db" 2>/dev/null || true
  chown -R rle:rle \
    "${INTERNAL_USB_PATH}/storage" \
    "${INTERNAL_USB_PATH}/reports" \
    "${INTERNAL_USB_PATH}/db" \
    "${INTERNAL_USB_PATH}/leaktest" \
    "${INTERNAL_USB_PATH}/friability" \
    "${INTERNAL_USB_PATH}/tapdensity" \
    "${INTERNAL_USB_PATH}/rss" \
    "${INTERNAL_USB_PATH}/dtcfr" \
    "${INTERNAL_USB_PATH}/dissolution" 2>/dev/null || true
}

_json_ok() {
  local f="$1"
  python3 -c 'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$f" 2>/dev/null
}

# Fill missing/empty USB JSON from SD mirror only. Never overwrite non-empty USB.
_promote_one_tree() {
  local sd_storage="$1"
  local usb_storage="$2"
  local f src dst
  if [ ! -d "$sd_storage" ] || [ ! -d "$usb_storage" ]; then
    return 0
  fi
  if ! _is_rw; then
    return 0
  fi
  for f in members.json recipes.json reports.json factorySettings.json roles.json \
           current_user.json session_power_audit_pending.json test_run.json \
           report_export_schedule.json audit_export_schedule.json; do
    src="${sd_storage}/${f}"
    dst="${usb_storage}/${f}"
    if [ ! -f "$src" ]; then
      continue
    fi
    if [ -f "$dst" ] && [ -s "$dst" ]; then
      # USB has content — keep it. Only refill truly empty placeholders.
      if [ "$(wc -c < "$dst" 2>/dev/null || echo 0)" -gt 4 ]; then
        continue
      fi
      # 2-byte [] / {} on USB with richer SD — promote SD.
      if ! _json_ok "$src"; then
        continue
      fi
      # Prefer richer SD list/dict over empty USB placeholder.
      if python3 - "$src" "$dst" <<'PY'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
try:
    s = json.load(open(src, encoding="utf-8"))
    d = json.load(open(dst, encoding="utf-8"))
except Exception:
    raise SystemExit(1)
def score(x):
    if isinstance(x, list):
        return len(x)
    if isinstance(x, dict):
        return len(x)
    return 0
raise SystemExit(0 if score(s) > score(d) else 1)
PY
      then
        cp -a "$src" "$dst" 2>/dev/null || true
        _log "promoted ${f} from ${sd_storage} -> ${usb_storage} (USB was empty/placeholder)"
      fi
      continue
    fi
    if ! _json_ok "$src"; then
      continue
    fi
    cp -a "$src" "$dst" 2>/dev/null || true
    _log "promoted ${f} from ${sd_storage} -> ${usb_storage} (USB missing)"
  done
  sync || true
  chown -R rle:rle "$usb_storage" 2>/dev/null || true
}

_promote_sd_mirror_to_usb() {
  _promote_one_tree "/opt/kiosk/storage" "${INTERNAL_USB_PATH}/storage"
  _promote_one_tree "/opt/leaktest/storage" "${INTERNAL_USB_PATH}/leaktest/storage"
  _promote_one_tree "/opt/friability/storage" "${INTERNAL_USB_PATH}/friability/storage"
  _promote_one_tree "/opt/tapdensity/storage" "${INTERNAL_USB_PATH}/tapdensity/storage"
  _promote_one_tree "/opt/rss/storage" "${INTERNAL_USB_PATH}/rss/storage"
  _promote_one_tree "/opt/dtcfr/storage" "${INTERNAL_USB_PATH}/dtcfr/storage"
  _promote_one_tree "/opt/dissolution/storage" "${INTERNAL_USB_PATH}/dissolution/storage"
  # Also honour active APP_ROOT if it is an unexpected path.
  case "${APP_ROOT:-}" in
    ""|/opt/kiosk|/opt/leaktest|/opt/friability|/opt/tapdensity|/opt/rss|/opt/dtcfr|/opt/dissolution) ;;
    *)
      _promote_one_tree "${APP_ROOT}/storage" "${INTERNAL_USB_PATH}/storage"
      ;;
  esac
}

_repair_once() {
  _log "repairing $PART for $INTERNAL_USB_PATH"
  # A FAT volume the kernel marked read-only stays read-only until it is
  # unmounted, repaired, and mounted again. Remount alone does not clear that.
  if ! _umount_usb; then
    if _try_remount_rw; then
      _log "remount,rw succeeded while the device was busy"
      return 0
    fi
    return 1
  fi
  _fsck_part
  if ! _mount_usb; then
    _log "WARNING: remount failed"
    return 1
  fi
  if _is_rw; then
    return 0
  fi
  _try_remount_rw
}

_sync_only() {
  if mountpoint -q "$INTERNAL_USB_PATH" 2>/dev/null; then
    sync 2>/dev/null || true
    _run_root sync 2>/dev/null || true
    if _is_rw; then
      touch "$INTERNAL_USB_PATH/.kiosk_clean_sync" 2>/dev/null && rm -f "$INTERNAL_USB_PATH/.kiosk_clean_sync" 2>/dev/null || true
    fi
    _log "sync done"
  fi
  exit 0
}

main() {
  if [[ "${1:-}" == "sync" ]]; then
    _sync_only
  fi

  mkdir -p /run/lock
  exec 9>/run/lock/kiosk-internal-usb.lock
  if ! flock -w 180 9; then
    _log "another USB repair is still running"
    exit 0
  fi

  if ! _resolve_part; then
    _log "no internal USB partition found — app will use SD fallback"
    exit 0
  fi

  _harden_fstab

  local need_repair=0
  if _is_mounted; then
    if _opts_lock_on_error; then
      _log "live mount still locks read-only on FAT error — applying read-write options"
      if _try_remount_rw && ! _opts_lock_on_error && _is_rw; then
        _log "remounted read-write without unmounting"
      else
        need_repair=1
      fi
    elif ! _is_rw; then
      _log "USB mounted but not writable (likely remount-ro after power loss)"
      need_repair=1
    fi
  else
    # Not mounted yet: fsck before first mount so dirty FAT is cleaned.
    need_repair=1
  fi

  if [ "$need_repair" -eq 1 ]; then
    local attempt
    for attempt in 1 2 3; do
      if _repair_once; then
        break
      fi
      _log "repair attempt $attempt failed — retrying"
      sleep 1
    done
  fi

  if _is_mounted && ! _is_rw; then
    _log "still RO — final repair pass"
    _repair_once || true
  fi

  if _is_mounted && _is_rw; then
    _ensure_dirs
    _promote_sd_mirror_to_usb
    _log "USB OK (rw) on $PART"
    exit 0
  fi

  _log "WARNING: USB not writable after repair — SD fallback will be used"
  exit 0
}

main "$@"
