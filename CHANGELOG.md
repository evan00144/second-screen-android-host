# Changelog

## 0.23.0

### Added

- Wi-Fi connection alongside USB. Turn it on in Quick Settings (or `extendo wifi on`), tap
  **PAIR WI-FI** in the app and type the 6-digit code GNOME shows. The host is found over
  mDNS (`_extendo._tcp`) or by address; traffic is TLS with a pinned certificate, pairing
  uses SPAKE2, and each tablet gets a revocable token (`extendo forget`).
- Automatic transport choice in the app: USB first, Wi-Fi as fallback, with a switch to USB
  when the cable is plugged in and an immediate fall back to Wi-Fi when it is removed.
- Adaptive bitrate, a low-latency Wi-Fi lock and DSCP marking for Wi-Fi streams.

### Changed

- The Debian package depends on `openssl` and recommends `avahi-daemon`.

## 0.22.0

First release under the Extendo name.

### Added

- Debian package `extendo_0.22.0_all.deb` for the Linux host: `extendo.service` user
  service, D-Bus activation, GNOME Shell 50 Quick Settings extension, and the Android app
  bundled at `/usr/share/extendo/extendo.apk`.
- Signed Android release APK (`io.github.evan00144.extendo`).
- `extendo` command: `status`, `on`, `off`, `auto-launch on|off`.
- New visual identity and adaptive Android icon.

### Changed

- Renamed from "Second Screen" to Extendo: new Android application ID, D-Bus name, systemd
  unit, extension UUID and settings directory (`~/.config/extendo`, imported once from the
  old location). The Android app installs alongside the old one; see
  [docs/migration-to-extendo.md](docs/migration-to-extendo.md).
- `scripts/linux/install.sh` replaces `install-host.sh` and migrates older source installs.

### Fixed

- Stutter during motion: the device dropped frames during short transport bursts and then
  had to wait for the next keyframe. Measured on a Lenovo TB336FU, motion now decodes at the
  full stream rate (30 fps) instead of 5–22 fps.
