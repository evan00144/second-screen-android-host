# Changelog

## 0.24.0

### Added

- Touch, pen and mouse input from the device to the extended display (Linux host, GNOME 50):
  up to 10 fingers, stylus hover/click/right-click and mouse buttons and wheel, injected
  through a Mutter RemoteDesktop session linked to the virtual monitor. Input pauses while
  the computer is locked. Switches: **Allow touch input** in Quick Settings,
  `extendo touch on|off`, and **Touch input** in the app.
- H.265 streaming when the device has a hardware HEVC decoder and the host a VA-API H.265
  encoder; `extendo-host --codec auto|h264|h265`. H.264 stays the fallback.
- In-stream menu on the device (Back key): connection details, stats, touch switch, pairing,
  forget, disconnect/reconnect and exit. Toasts for connect and touch state.
- The device asks for a keyframe as soon as it loses one, and reports what it received and
  rendered four times a second; the Wi-Fi bitrate control uses these reports.
- Cancel action on the GNOME pairing notification.
- `extendo-host --check` lists H.265 encoders and reports an active `ufw` firewall.

### Changed

- An idle desktop is re-sent only a few times after each change (`--refresh-count`, default
  3) instead of continuously, so an idle stream uses almost no bandwidth.
- Tapping the stream no longer toggles the stats overlay, because taps are input now. A
  small **FPS** button in the bottom-right corner shows or hides it. **Show stats** in the
  menu does the same. **Stats button** in the menu hides the button. The app remembers both
  settings.
- Clearer messages in the app: which transport it is connecting over, the host's own reason
  when it refuses (for example a locked computer), and a firewall hint when a discovered
  computer cannot be reached over Wi-Fi.
- Handshake features are negotiated, so 0.24 apps and hosts keep working with 0.23 and the
  Windows host.
- Motion streams at about 60 fps instead of about 46: the virtual monitor now runs at 1.5×
  the target frame rate (90 Hz for 60 fps), because Mutter drops frames painted too soon
  after the previous one. `extendo-host --capture-fps` overrides the monitor rate.

### Fixed

- Decoded frames are shown as soon as the decoder returns them. Before, a frame could be
  shown one frame late, and the last frame before the screen went still waited for a
  refresh.
- The GNOME extension no longer turns Wi-Fi off, or turns auto-launch and touch on, when the
  service stops or restarts.
- A mouse tap that arrives without a button state counts as a left click.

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
