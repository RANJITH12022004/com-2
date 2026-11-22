# CFR kiosk (multi-product)

Multi-project production image. Only one product runs at a time.

| Product | Tree | Switch |
|---------|------|--------|
| Hardness CFR | `/opt/kiosk` | `sudo run hardness CFR` |
| Leak Test | `/opt/leaktest` | `sudo run leaktest cfr` |
| Friability | `/opt/friability` | `sudo run friability cfr` |
| Tap Density | `/opt/tapdensity` | `sudo run tapdensity cfr` |
| RSS Sieve Shaker | `/opt/rss` | `sudo run rss cfr` |
| Disintegration Bath | `/opt/dtcfr` | `sudo run dtcfr` |
| Dissolution Auto Sampler | `/opt/dissolution` | `sudo run dissolution cfr` |

## First boot (freshly written SD)

The image does **not** start the UI until a project is selected.

1. `sudo mount-internal-usb`
2. `sudo run hardness CFR` **or** `sudo run leaktest cfr` **or** `sudo run friability cfr` **or** `sudo run tapdensity cfr` **or** `sudo run rss cfr` **or** `sudo run dtcfr` **or** `sudo run dissolution cfr`

That choice is saved in `/etc/kiosk/active.env`. Later boots start that product’s UI on tty1.

Do **not** run `sudo mount USB internal` — that invokes `/bin/mount`. Use `sudo mount-internal-usb` or `sudo kiosk mount usb internal`.

### Switch later

Plug a keyboard and press Ctrl+Alt+F3 (or SSH as `rle`):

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

ESP firmware is **not** interchangeable. Each product talks a different MCU protocol. Switching the OS does not flash the instrument.

## Operator commands

```bash
sudo mount-internal-usb
sudo run hardness CFR
sudo run leaktest cfr
sudo run friability cfr
sudo run tapdensity cfr
sudo run rss cfr
sudo run dtcfr
sudo run dissolution cfr
sudo kiosk status
sudo kiosk mount usb internal
```

## Platform (shared)

- SQLite audit trail with USB export verify + 24h purge
- Report approval / preview lock, PDF, A4 & thermal print
- Factory settings: auto-logout, password reset period, biometric master, load-cell range
- RBAC permission cards, approval-verify tokens
- Desktop Client API via `bridge.py` (`/api/desktop/v1/*`)
- Internal USB storage vs external export pendrive
- Hardness storage: `/media/usb_internal/{storage,reports,db}`
- Leak Test storage: `/media/usb_internal/leaktest/{storage,reports,db}`
- Friability storage: `/media/usb_internal/friability/{storage,reports,db}`
- Tap Density storage: `/media/usb_internal/tapdensity/{storage,reports,db}`
- RSS storage: `/media/usb_internal/rss/{storage,reports,db}`
- Disintegration storage: `/media/usb_internal/dtcfr/{storage,reports,db}`
- Dissolution storage: `/media/usb_internal/dissolution/{storage,reports,db}`

## Hardness domain

- Parameters: Thickness, Diameter/Length/Width, Hardness, Weight (T1/T2 tolerances)
- ESP UART: TARE, LOAD, DZ/DS, DIM, HARD, HOME, BO, load validation
- Scale UART API: `/api/scale/status`, `/api/scale/read`
- Validation (load + distance) and calibration (load + distance zero/span)

## Production install / image

```bash
sudo /opt/kiosk/scripts/install_all_cfr_projects.sh
sudo /opt/kiosk/scripts/install_kiosk_system.sh
sudo /opt/kiosk/scripts/make-production-image.sh
```

`make-production-image.sh` always strips `/etc/kiosk/active.env` from the clone so a flashed card boots to the terminal.

See `README_AUTOSTART.md` and `HARDWARE_SETUP.md`.
