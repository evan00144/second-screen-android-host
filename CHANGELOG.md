# Changelog

## Unreleased (Windows host 0.22.0)

### Added

- Windows host (`extendo-host.exe`) automatic ADB integration ported from the Linux host:
  event-driven `adb track-devices`, automatic `adb reverse` on connect/reconnect, automatic
  Android app launch (`--no-auto-launch` / `--no-adb` to override), and installed Android
  app version check against `version.json`.
- Windows system tray mode (`--tray`) with live connection/streaming status, On/Off toggle,
  Auto-launch toggle, opt-in Windows login autostart, log file shortcut, and clean Exit.
- Embedded Extendo icon and Windows `VERSIONINFO` resource generated from `version.json`
  (`0.22.0`), plus `--version` CLI flag and C++ host unit tests (`extendo-host-tests`).
- Windows release packager (`scripts/build-windows-release.ps1`) producing
  `dist/extendo-windows-0.22.0-x64.zip` with host, test-signed driver package, verified
  signed APK, install instructions, and `SHA256SUMS`.
- GitHub Actions workflow (`.github/workflows/windows-host.yml`) building `extendo-host.exe`,
  running unit tests, and uploading unsigned CI artifacts.

### Changed

- Unified Windows host version and product metadata with `version.json` (`0.22.0`).
- Renamed `scripts/phase16-{release,check,diagnostics}.ps1` to
  `scripts/windows-{build,check,diagnostics}.ps1`.

### Fixed

- Raised Windows host socket send buffer (`SO_SNDBUF`) from 32 KiB to 256 KiB so full H.264
  IDR keyframes (~100+ KB) do not block `send()` across ADB round trips.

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
