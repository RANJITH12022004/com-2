# kiosk udisks2 ensure (USB export)

Minimal boot harden so external FAT32/exFAT export mounts work.

## Installed on Pi
- `/opt/dtcfr/scripts/kiosk_ensure_udisks2.sh`
- `/etc/systemd/system/kiosk-udisks2-ensure.service` (enabled)
- `/etc/systemd/system/kiosk-bridge.service.d/udisks2-export.conf`
- `app.py` `_udisks2_active()` activates D-Bus udisks2 on demand

## Reverse
```bash
sudo systemctl disable --now kiosk-udisks2-ensure.service
sudo rm -f /etc/systemd/system/kiosk-udisks2-ensure.service
sudo rm -f /etc/systemd/system/kiosk-bridge.service.d/udisks2-export.conf
sudo systemctl daemon-reload
# restore app.py from previous commit if desired
```
