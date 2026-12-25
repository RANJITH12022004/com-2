# COM-2 — Laboratory Instrument Software

A combined repository of laboratory testing instrument kiosk applications and a desktop companion client. The project brings multiple instrument-specific application trees into one shared source repository.

## Components

| Directory | Instrument or application |
| --- | --- |
| `kiosk/` | Hardness tester |
| `leaktest/` | Leak tester |
| `friability/` | Friability tester |
| `tapdensity/` | Tap density tester |
| `rss/` | Sieve shaker |
| `dtcfr/` | Disintegration tester |
| `dissolution/` | Dissolution tester |
| `client-software-V1/` | Desktop companion client |

## Architecture

- The kiosk applications use a Python backend with a browser-based operator interface. Instrument-specific modules cover test workflows, calculations, reporting, auditing and hardware interaction.
- The Electron desktop client connects to compatible kiosks, supports report and audit-document retrieval, and includes incremental synchronization and scheduled-backup components.
- Each application tree contains its own requirements and operating documentation. Hardware configuration and dependencies vary between instrument types.

**Stack:** Python, HTML, CSS, JavaScript, Electron.

This repository contains hardware-dependent application source. Setup and operation require authorized access to compatible lab instruments and the appropriate environment. Software features are not, by themselves, proof of regulatory certification or validation.
