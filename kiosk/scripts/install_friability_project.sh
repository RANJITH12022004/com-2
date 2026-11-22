#!/usr/bin/env bash
# Install Friablity-cfr as /opt/friability for the multi-project selector.
# NEVER copies product systemd units or runs product install_kiosk_system.sh.
#
#   sudo /opt/kiosk/scripts/install_friability_project.sh
set -euo pipefail

PLATFORM_ROOT="${PLATFORM_ROOT:-/opt/kiosk}"
DEST="${FRIABILITY_ROOT:-/opt/friability}"
REPO_URL="${FRIABILITY_REPO:-https://github.com/RANJITH12022004/Friablity-cfr.git}"
PINNED_SHA="${FRIABILITY_SHA:-4a2fbc738d2c8e867243f35bc20ba4e79622bc1f}"
KIOSK_USER="${KIOSK_USER:-rle}"
REVISION_FILE="${PLATFORM_ROOT}/config/friability.revision"

log() { echo "install-friability: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "run as root: sudo $0"

command -v git >/dev/null || die "git is required"
command -v python3 >/dev/null || die "python3 is required"

_ensure_launcher() {
  local launcher="$DEST/run_kiosk_app.sh"
  local marker="# CFR-PLATFORM-HONOR-STORAGE"
  if [[ -f "$launcher" ]] && grep -q "$marker" "$launcher"; then
    log "launcher already honors pre-set STORAGE_DIR"
    chmod 0755 "$launcher"
    return 0
  fi
  # Friability upstream has no run_kiosk_app.sh — create one that honors selector env.
  cat >"$launcher" <<'EOF'
#!/usr/bin/env bash
# CFR-PLATFORM-HONOR-STORAGE
# When the platform selector already set storage paths, use them.
# Otherwise prefer internal USB root storage, else SD fallback under APP_ROOT.
set -euo pipefail
APP_ROOT="${APP_ROOT:-/opt/friability}"
PYTHON="${PYTHON:-$APP_ROOT/venv/bin/python3}"
INTERNAL_USB_PATH="${INTERNAL_USB_PATH:-/media/usb_internal}"

cd "$APP_ROOT"

if [ -n "${STORAGE_DIR:-}" ] && [ -n "${REPORTS_DIR:-}" ] && [ -n "${AUDIT_DB_DIR:-}" ]; then
  mkdir -p "$STORAGE_DIR" "$REPORTS_DIR" "$AUDIT_DB_DIR" 2>/dev/null || true
  export APP_ROOT PYTHONUNBUFFERED=1
  export FLASK_HOST="${FLASK_HOST:-0.0.0.0}"
  echo "run_kiosk_app: using selector storage at $STORAGE_DIR" >&2
  exec "$PYTHON" "$APP_ROOT/bridge.py"
fi

if mountpoint -q "$INTERNAL_USB_PATH" 2>/dev/null; then
  export STORAGE_DIR="${STORAGE_DIR:-$INTERNAL_USB_PATH/friability/storage}"
  export REPORTS_DIR="${REPORTS_DIR:-$INTERNAL_USB_PATH/friability/reports}"
  export AUDIT_DB_DIR="${AUDIT_DB_DIR:-$INTERNAL_USB_PATH/friability/db}"
else
  export STORAGE_DIR="$APP_ROOT/storage"
  export REPORTS_DIR="$APP_ROOT/reports"
  export AUDIT_DB_DIR="$APP_ROOT/db"
fi

export APP_ROOT PYTHONUNBUFFERED=1
export FLASK_HOST="${FLASK_HOST:-0.0.0.0}"
exec "$PYTHON" "$APP_ROOT/bridge.py"
EOF
  chmod 0755 "$launcher"
  log "created $launcher (honor-storage)"
}

_strip_product_units() {
  # Never install product-shipped systemd units; platform owns the stack.
  rm -f /etc/systemd/system/kiosk-console-vt.service \
        /etc/systemd/system/kiosk-display-guard.service 2>/dev/null || true
  # Do not copy unit files from the product tree into /etc.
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

_ensure_launcher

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
# Import as root may create UART owner locks that the rle service cannot open.
rm -f /tmp/friability_uart_owner.lock /tmp/*_uart_owner.lock 2>/dev/null || true

if id "$KIOSK_USER" >/dev/null 2>&1; then
  chown -R "$KIOSK_USER:$KIOSK_USER" "$DEST"
fi
chmod +x "$DEST/run_kiosk_app.sh" "$DEST/run_hardness_bridge.sh" "$DEST/start_kiosk.sh" 2>/dev/null || true

log "done. tree=$DEST sha=$SHA"
log "did NOT install Friability systemd units"
echo "FRIABILITY_ROOT=$DEST"
echo "FRIABILITY_SHA=$SHA"
