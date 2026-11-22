# Kiosk autostart (multi-project)

A freshly written SD card boots to an autologin shell on tty1. It does **not** start Chromium until a project is selected.

## Commissioning

```bash
sudo mount-internal-usb
sudo run hardness CFR
# or
sudo run leaktest cfr
# or
sudo run friability cfr
# or
sudo run tapdensity cfr
# or
sudo run rss cfr
# or
sudo run dtcfr
# or
sudo run dissolution cfr
```

`sudo run` writes `/etc/kiosk/active.env`, masks tty1 getty, and starts:

- `kiosk-bridge.service` — Flask API for the selected tree (`/opt/kiosk`, `/opt/leaktest`, `/opt/friability`, `/opt/tapdensity`, `/opt/rss`, `/opt/dtcfr`, or `/opt/dissolution`)
- `kiosk-display.service` — X11 + Chromium on tty1
- `kiosk-watchdog.timer` — storage / API / display health

Later boots start that project automatically.

Do not run `sudo mount USB internal` (that is `/bin/mount`). Use `sudo mount-internal-usb`.

## After copy/update of `/opt/kiosk`

```bash
sudo /opt/kiosk/scripts/install_kiosk_system.sh
sudo reboot
```

If `/etc/kiosk/active.env` is present, the installer restarts the selected UI. If it is absent, the installer leaves tty1 as a shell.

## Switch product

Ctrl+Alt+F3 or SSH:

```bash
sudo kiosk status
sudo run hardness CFR
sudo run leaktest cfr
sudo run friability cfr
sudo run tapdensity cfr
sudo run rss cfr
sudo run dtcfr
sudo run dissolution cfr
```

Only one bridge may own port 5000, `/dev/serial0`, printers, and the biometric UART.

## Service management

```bash
sudo systemctl status kiosk-bridge.service kiosk-display.service
sudo journalctl -u kiosk-bridge.service -n 50
tail -f /home/rle/kiosk_bridge.log
sudo kiosk status
```

Units refuse to start when `/etc/kiosk/active.env` is missing (`ConditionPathExists`). The watchdog does nothing in that state.

## Troubleshooting

### HDMI shows a terminal after flashing an image

That is first boot. Mount USB and `sudo run` a project.

### HDMI shows a terminal after a project was already selected

1. `sudo kiosk status` — if `unprovisioned`, run `sudo run hardness CFR`
2. `systemctl is-enabled getty@tty1.service` — should be masked after `sudo run`
3. `sudo journalctl -u kiosk-display.service -n 50`

### Wrong product data / mixed members.json

Each product has an isolated USB tree:

- Hardness: `/media/usb_internal/storage`
- Leak Test: `/media/usb_internal/leaktest/storage`
- Friability: `/media/usb_internal/friability/storage`
- Tap Density: `/media/usb_internal/tapdensity/storage`
- RSS: `/media/usb_internal/rss/storage`
- Disintegration: `/media/usb_internal/dtcfr/storage`
- Dissolution: `/media/usb_internal/dissolution/storage`

Do not copy those trees over each other.

### API / Chromium down

Watchdog restarts bridge and display every minute while a project is selected. Logs: `/home/rle/kiosk_bridge.log`.

## Notes

- Services run as user `rle`
- Logs: `/home/rle/kiosk_bridge.log`
- Operator console: tty3 autologin (`rle`)
