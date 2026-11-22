#!/usr/bin/env bash
# One-shot installer: run after copying/replacing /opt/kiosk on the Pi.
#   sudo /opt/kiosk/scripts/install_kiosk_system.sh
#
# Installs systemd units, USB fstab, display profile, PATH helpers, and enables
# services. Units have ConditionPathExists=/etc/kiosk/active.env — they start
# only after `sudo run hardness CFR` / leaktest / friability / tapdensity / rss.
set -euo pipefail

APP_ROOT="${APP_ROOT:-/opt/kiosk}"
KIOSK_USER="${KIOSK_USER:-rle}"
KIOSK_HOME="$(getent passwd "$KIOSK_USER" | cut -d: -f6)"
ACTIVE_ENV="/etc/kiosk/active.env"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $APP_ROOT/scripts/install_kiosk_system.sh" >&2
  exit 1
fi

echo "==> Hardening script permissions + PATH helpers"
/bin/bash "$APP_ROOT/scripts/kiosk_harden_permissions.sh"

echo "==> Installing operator commands"
install -m 0755 "$APP_ROOT/scripts/mount-internal-usb" /usr/local/sbin/mount-internal-usb
install -m 0755 "$APP_ROOT/scripts/kiosk_run_project.sh" /usr/local/sbin/run
install -m 0755 "$APP_ROOT/scripts/kiosk_cli.sh" /usr/local/sbin/kiosk

echo "==> Internal USB mount (fstab + directories)"
INTERNAL_USB_UUID=""
if [ -f "$APP_ROOT/config/internal_usb.env" ]; then
  # shellcheck disable=SC1090
  source "$APP_ROOT/config/internal_usb.env"
fi
if setup_out="$(/bin/bash "$APP_ROOT/scripts/kiosk_setup_internal_usb.sh" 2>&1)"; then
  echo "$setup_out"
  detected="$(echo "$setup_out" | awk -F= '/^INTERNAL_USB_UUID=/{print $2}')"
  [ -n "$detected" ] && INTERNAL_USB_UUID="$detected"
else
  echo "$setup_out" >&2
  echo "WARN: internal USB setup failed — API will use SD-card fallback paths" >&2
fi
if [ -z "$INTERNAL_USB_UUID" ]; then
  INTERNAL_USB_UUID="D444-057C"
fi

echo "==> Installing systemd units"
mkdir -p "$APP_ROOT/config" /etc/kiosk
cat >"$APP_ROOT/config/internal_usb.env" <<EOF
INTERNAL_USB_UUID=${INTERNAL_USB_UUID}
INTERNAL_USB_PKNAME=sda
INTERNAL_USB_PARTITION=/dev/sda1
EOF
chmod 644 "$APP_ROOT/config/internal_usb.env"
if [ -f "$APP_ROOT/config/projects.conf" ]; then
  install -m 0644 "$APP_ROOT/config/projects.conf" /etc/kiosk/projects.conf
fi

sed -e "s/INTERNAL_USB_UUIDS=.*/INTERNAL_USB_UUIDS=${INTERNAL_USB_UUID}/" \
    -e "s/INTERNAL_USB_UUID=.*/INTERNAL_USB_UUID=${INTERNAL_USB_UUID}/" \
    "$APP_ROOT/kiosk-bridge.service" > "/tmp/kiosk-bridge.service"
cp /tmp/kiosk-bridge.service /etc/systemd/system/kiosk-bridge.service
cp "$APP_ROOT/kiosk-display.service" /etc/systemd/system/kiosk-display.service
cp "$APP_ROOT/kiosk-watchdog.service" /etc/systemd/system/kiosk-watchdog.service
cp "$APP_ROOT/kiosk-watchdog.timer" /etc/systemd/system/kiosk-watchdog.timer

if [ -f "$APP_ROOT/config/99-kiosk-internal-usb.rules" ]; then
  sed "s/ID_FS_UUID}==\"[^\"]*\"/ID_FS_UUID}==\"${INTERNAL_USB_UUID}\"/" \
    "$APP_ROOT/config/99-kiosk-internal-usb.rules" > /tmp/99-kiosk-internal-usb.rules
  cp /tmp/99-kiosk-internal-usb.rules /etc/udev/rules.d/99-kiosk-internal-usb.rules
  udevadm control --reload-rules 2>/dev/null || true
fi
cp "$APP_ROOT/kiosk-internal-usb-mount.service" /etc/systemd/system/kiosk-internal-usb-mount.service

# UUID/partition only — storage paths live in /etc/kiosk/active.env
mkdir -p /etc/systemd/system/kiosk-bridge.service.d
cat >/etc/systemd/system/kiosk-bridge.service.d/internal-usb.conf <<EOF
[Service]
Environment=INTERNAL_USB_PATH=/media/usb_internal
Environment=INTERNAL_USB_UUIDS=${INTERNAL_USB_UUID}
Environment=INTERNAL_USB_UUID=${INTERNAL_USB_UUID}
Environment=INTERNAL_USB_PKNAME=sda
Environment=INTERNAL_USB_PARTITION=/dev/sda1
EOF

echo "==> User session files ($KIOSK_USER)"
install -o "$KIOSK_USER" -g "$KIOSK_USER" -m 0755 "$APP_ROOT/config/xinitrc" "$KIOSK_HOME/.xinitrc"
install -o "$KIOSK_USER" -g "$KIOSK_USER" -m 0644 "$APP_ROOT/config/bash_profile" "$KIOSK_HOME/.bash_profile"

mkdir -p "$KIOSK_HOME/.config/kanshi"
install -o "$KIOSK_USER" -g "$KIOSK_USER" -m 0644 "$APP_ROOT/config/kanshi-config" "$KIOSK_HOME/.config/kanshi/config"

if [ -f "$KIOSK_HOME/.config/labwc/rc.xml" ]; then
  sed -i 's/mapToOutput="HDMI-A-1"/mapToOutput="HDMI-A-2"/g' "$KIOSK_HOME/.config/labwc/rc.xml" || true
fi

echo "==> tty1 autologin (used only while unprovisioned) + tty3 operator console"
systemctl unmask getty@tty1.service 2>/dev/null || true
GETTY_DROPIN="/etc/systemd/system/getty@tty1.service.d"
mkdir -p "$GETTY_DROPIN"
if [ -f "$GETTY_DROPIN/autologin.conf.disabled" ] && [ ! -f "$GETTY_DROPIN/autologin.conf" ]; then
  mv "$GETTY_DROPIN/autologin.conf.disabled" "$GETTY_DROPIN/autologin.conf"
fi
install -m 0644 "$APP_ROOT/config/getty-autologin.conf" "$GETTY_DROPIN/autologin.conf"
# Restore override.conf if we previously disabled it and nothing else is there
if [ -f "$GETTY_DROPIN/override.conf.disabled" ] && [ ! -f "$GETTY_DROPIN/override.conf" ]; then
  mv "$GETTY_DROPIN/override.conf.disabled" "$GETTY_DROPIN/override.conf"
fi

GETTY3_DROPIN="/etc/systemd/system/getty@tty3.service.d"
mkdir -p "$GETTY3_DROPIN"
install -m 0644 "$APP_ROOT/config/getty-autologin.conf" "$GETTY3_DROPIN/autologin.conf"
systemctl unmask getty@tty3.service 2>/dev/null || true
systemctl enable getty@tty3.service
systemctl start getty@tty3.service 2>/dev/null || true

echo "==> Enabling platform services"
systemctl daemon-reload
systemctl enable kiosk-bridge.service kiosk-display.service kiosk-watchdog.timer kiosk-internal-usb-mount.service
systemctl enable --now kiosk-internal-usb-mount.service 2>/dev/null || true

if [ -f "$ACTIVE_ENV" ]; then
  echo "==> Provisioned (${ACTIVE_ENV} present) — starting selected project, masking tty1 getty"
  systemctl stop getty@tty1.service 2>/dev/null || true
  systemctl mask getty@tty1.service 2>/dev/null || true
  systemctl restart kiosk-bridge.service
  systemctl restart kiosk-display.service
  systemctl start kiosk-watchdog.timer
else
  echo "==> Unprovisioned — not starting kiosk UI. tty1 is an autologin shell."
  echo "    Next: sudo mount-internal-usb && sudo run hardness CFR"
  echo "         (or: leaktest cfr | friability cfr | tapdensity cfr | rss cfr | dtcfr | dissolution cfr)"
  systemctl unmask getty@tty1.service 2>/dev/null || true
  systemctl enable getty@tty1.service
  systemctl start getty@tty1.service 2>/dev/null || true
  systemctl stop kiosk-display.service 2>/dev/null || true
  systemctl stop kiosk-bridge.service 2>/dev/null || true
  systemctl stop kiosk-watchdog.timer 2>/dev/null || true
fi

echo "==> Status"
systemctl --no-pager is-enabled kiosk-bridge.service kiosk-display.service kiosk-watchdog.timer || true
systemctl --no-pager is-active kiosk-bridge.service kiosk-display.service 2>/dev/null || true
if [ -f "$ACTIVE_ENV" ]; then
  echo "active.env:"
  cat "$ACTIVE_ENV"
else
  echo "(unprovisioned — no $ACTIVE_ENV)"
fi
findmnt /media/usb_internal 2>/dev/null || echo "(usb_internal not mounted)"
echo "Done. Reboot recommended: sudo reboot"
