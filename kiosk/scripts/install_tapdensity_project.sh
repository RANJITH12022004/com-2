#!/usr/bin/env bash
# Install tapdensity_rle as /opt/tapdensity for the multi-project selector.
# NEVER copies product systemd units or runs product install_kiosk_system.sh.
#
#   sudo /opt/kiosk/scripts/install_tapdensity_project.sh
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
DEST="${TAPDENSITY_ROOT:-/opt/tapdensity}"
REPO_URL="${TAPDENSITY_REPO:-https://github.com/RANJITH12022004/tapdensity_rle.git}"
PINNED_SHA="${TAPDENSITY_SHA:-566dabb9b2a9a3bf4cb3f3fbb3c557f03bd3a1bb}"
KIOSK_USER="${KIOSK_USER:-rle}"
REVISION_FILE="${PLATFORM_ROOT}/config/tapdensity.revision"

log() { echo "install-tapdensity: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "run as root: sudo $0"

command -v git >/dev/null || die "git is required"
command -v python3 >/dev/null || die "python3 is required"

_patch_launcher() {
  local launcher="$DEST/run_kiosk_app.sh"
  local marker="# CFR-PLATFORM-HONOR-STORAGE"
  [[ -f "$launcher" ]] || die "missing $launcher after clone"
  if grep -q "$marker" "$launcher"; then
    log "launcher already honors pre-set STORAGE_DIR"
    return 0
  fi
  local tmp
  tmp="$(mktemp)"
  cat >"$tmp" <<'EOF'
#!/usr/bin/env bash
# CFR-PLATFORM-HONOR-STORAGE
# When the platform selector already set storage paths, do not fall back to
# Hardness /media/usb_internal/storage or SD-card APP_ROOT/storage.
set -euo pipefail
APP_ROOT="${APP_ROOT:-/opt/tapdensity}"
PYTHON="${PYTHON:-$APP_ROOT/venv/bin/python3}"
if [ -n "${STORAGE_DIR:-}" ] && [ -n "${REPORTS_DIR:-}" ] && [ -n "${AUDIT_DB_DIR:-}" ]; then
  cd "$APP_ROOT"
  mkdir -p "$STORAGE_DIR" "$REPORTS_DIR" "$AUDIT_DB_DIR" 2>/dev/null || true
  export APP_ROOT PYTHONUNBUFFERED=1
  export FLASK_HOST="${FLASK_HOST:-0.0.0.0}"
  echo "run_kiosk_app: using selector storage at $STORAGE_DIR" >&2
  exec "$PYTHON" "$APP_ROOT/bridge.py"
fi
EOF
  tail -n +2 "$launcher" >>"$tmp"
  cat "$tmp" >"$launcher"
  rm -f "$tmp"
  chmod 0755 "$launcher"
  log "patched $launcher to honor selector STORAGE_DIR"
}

_strip_product_units() {
  rm -f /etc/systemd/system/kiosk-console-vt.service \
        /etc/systemd/system/kiosk-display-guard.service 2>/dev/null || true
  rm -f "$DEST/kiosk-bridge.service" \
        "$DEST/kiosk-display.service" \
        "$DEST/kiosk-watchdog.service" \
        "$DEST/kiosk-internal-usb-mount.service" \
        "$DEST/kiosk-console-vt.service" 2>/dev/null || true
}

if [[ -d "$DEST/.git" ]]; then
  log "updating existing clone $DEST"
  git -C "$DEST" fetch --depth 1 origin "$PINNED_SHA" 2>/dev/null \
    || git -C "$DEST" fetch --depth 1 origin HEAD
  git -C "$DEST" checkout --force "$PINNED_SHA" \
    || git -C "$DEST" checkout --force FETCH_HEAD
else
  if [[ -e "$DEST" && ! -d "$DEST/.git" ]]; then
    die "$DEST exists but is not a git clone"
  fi
  log "cloning $REPO_URL -> $DEST (no venv)"
  GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 --filter=blob:none --sparse "$REPO_URL" "$DEST"
  git -C "$DEST" sparse-checkout set --no-cone '/*' '!/venv' '!/venv/**'
  git -C "$DEST" fetch --depth 1 origin "$PINNED_SHA" 2>/dev/null || true
  git -C "$DEST" checkout --force "$PINNED_SHA" 2>/dev/null || true
fi

rm -rf "$DEST/venv"
_strip_product_units

SHA="$(git -C "$DEST" rev-parse HEAD)"
log "revision $SHA"
mkdir -p "$(dirname "$REVISION_FILE")"
printf '%s\n' "$SHA" >"$REVISION_FILE"
chmod 644 "$REVISION_FILE"

_patch_launcher

log "creating venv at $DEST/venv"
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install --upgrade pip
"$DEST/venv/bin/pip" install -r "$DEST/requirements.txt"
"$DEST/venv/bin/pip" install 'flask-sock>=0.7.0' 'reportlab>=4.0' 'pillow>=10.0' 'simple-websocket>=1.0'

log "verifying import"
(
  cd "$DEST"
  APP_ROOT="$DEST" PYTHONPATH="$DEST" "$DEST/venv/bin/python3" -c 'import bridge, app, hardware_service'
)
rm -f /tmp/*_uart_owner.lock 2>/dev/null || true

if id "$KIOSK_USER" >/dev/null 2>&1; then
  chown -R "$KIOSK_USER:$KIOSK_USER" "$DEST"
fi
chmod +x "$DEST/run_kiosk_app.sh" "$DEST/run_hardness_bridge.sh" "$DEST/start_kiosk.sh" 2>/dev/null || true

log "done. tree=$DEST sha=$SHA"
log "did NOT install Tap Density systemd units"
echo "TAPDENSITY_ROOT=$DEST"
echo "TAPDENSITY_SHA=$SHA"
