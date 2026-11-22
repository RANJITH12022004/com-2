#!/usr/bin/env bash
# Platform wrapper used by kiosk-bridge.service.
# Reads /etc/kiosk/active.env then execs that product's run_kiosk_app.sh.
set -euo pipefail

ACTIVE_ENV="${KIOSK_ACTIVE_ENV:-/etc/kiosk/active.env}"
if [[ ! -f "$ACTIVE_ENV" ]]; then
  echo "run_active_app: $ACTIVE_ENV missing (unprovisioned — use sudo run hardness CFR | leaktest cfr | friability cfr | tapdensity cfr | rss cfr | dtcfr | dissolution cfr)" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ACTIVE_ENV"
set +a

APP_ROOT="${APP_ROOT:?APP_ROOT not set in $ACTIVE_ENV}"
PYTHON="${PYTHON:-$APP_ROOT/venv/bin/python3}"
LAUNCHER="$APP_ROOT/run_kiosk_app.sh"

if [[ ! -d "$APP_ROOT" ]]; then
  echo "run_active_app: APP_ROOT does not exist: $APP_ROOT" >&2
  exit 1
fi
if [[ ! -f "$LAUNCHER" ]]; then
  echo "run_active_app: missing launcher $LAUNCHER" >&2
  exit 1
fi
if [[ ! -x "$PYTHON" ]]; then
  echo "run_active_app: missing python $PYTHON" >&2
  exit 1
fi

export APP_ROOT PYTHON PYTHONUNBUFFERED=1
exec /bin/bash "$LAUNCHER"
