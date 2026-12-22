<p align="center">
  <img src="assets/brand/extendo-app-icon.svg" width="112" height="112" alt="Extendo logo">
</p>

<h1 align="center">Extendo</h1>

<p align="center"><strong>Extend your workspace.</strong></p>

Extendo turns your Android device into a second display for your Linux desktop over USB.

It creates a real extended monitor in GNOME (not a mirror), streams it as H.264 through
`adb reverse`, and shows it full screen on the device. Windows arrange, snap and move onto
it like on any other monitor.

> **Status:** early development. Releases ship a `.deb` for the Linux host and a signed APK.
> It has been tested on one setup (Ubuntu 26.04, GNOME Shell 50.1 on Wayland, AMD graphics
> with VA-API, a Lenovo TB336FU tablet).

## Features

- **Real extended monitor** created through Mutter's ScreenCast virtual-monitor API: no root,
  kernel module or EDID override.
- **USB connection** through `adb reverse`; no network setup.
- **Wi-Fi connection** alongside USB: pair once with a 6-digit code, then the app finds the
  computer over mDNS. Traffic is TLS with a pinned certificate. The app prefers USB and falls
  back to Wi-Fi when the cable is removed.
- **Touch, pen and mouse input** from the device: tap, drag, scroll and pinch on the extended
  display. Input pauses while the computer is locked and can be turned off on either side.
- **H.264 or H.265 encoding** with GStreamer: VA-API hardware encoding when available (H.265
  when the device has a hardware HEVC decoder), x264 software fallback otherwise.
- **Light on bandwidth**: an idle desktop sends almost nothing; the device asks for a keyframe
  when it loses one, and reports what it received so the Wi-Fi bitrate follows the link.
- **Plug and play**: the host follows `adb track-devices` events, prepares the connection and
  opens the Android app when the device is plugged in (can be turned off).
- **Monitor sized to the device**: the virtual monitor follows the device's aspect ratio
  (capped at 1920×1200 by default).
- **Remembers the arrangement**: the monitor's position in Settings › Displays is restored
  the next time the device connects.
- **GNOME Quick Settings toggle** to connect and disconnect the display, plus an `extendo`
  command-line tool.
- **Mouse cursor** drawn on the extended display.
- **Quick cleanup**: unplugging removes the monitor at once; closing only the app keeps it for
  a short grace period so switching apps on the device does not reshuffle your desktop.

## Platforms

| Component | Support |
| --- | --- |
| Linux host | GNOME on Wayland. Tested on GNOME Shell 50.1 (Ubuntu). Other GNOME versions with Mutter ScreenCast API v4 may work but are untested. |
| GNOME extension | Declares GNOME Shell 50 only (the only version tested). |
| Android app | Android 10 (API 29) or newer. |
| Windows host | Separate, older host with its own driver; see [docs/windows-host.md](docs/windows-host.md). |

X11 sessions, KDE and other desktops are not supported by the Linux host.

## Requirements

- GNOME on Wayland
- Python 3.10+ with PyGObject, GStreamer 1.22+ with `pipewiresrc`
- An encoder: VA-API (`gstreamer1.0-plugins-extra` on Ubuntu 26.04, `gstreamer1.0-plugins-bad`
  on older releases) or x264 (`gstreamer1.0-plugins-ugly`)
- `adb` (Android platform tools)
- An Android device with USB debugging enabled
- To build the Android app: JDK 17+, Gradle 8.7+, Android SDK platform 35

The `.deb` pulls these in. For a source install:

```bash
sudo apt install python3-gi gstreamer1.0-pipewire gstreamer1.0-plugins-extra \
                 gstreamer1.0-plugins-ugly adb
```

## Installation

### From a release (Ubuntu / Debian)

Download `extendo_<version>_all.deb` and `extendo-<version>.apk` from the
[releases page](https://github.com/evan00144/second-screen-android-host/releases), then:

```bash
sudo apt install ./extendo_<version>_all.deb
```

The package installs the host in `/usr/lib/extendo`, the `extendo-host` and `extendo`
commands, the `extendo.service` user service (enabled for all users, started with the
graphical session) and the GNOME Shell extension. Then, as your desktop user:

1. Log out and back in.
2. `gnome-extensions enable extendo@evan00144.github.io` (or use the Extensions app).

The `.deb` only declares support for GNOME Shell 50, the only version tested so far.

### From a source checkout

```bash
git clone https://github.com/evan00144/second-screen-android-host.git extendo
cd extendo
scripts/linux/install.sh --check   # preflight: reports what would change, changes nothing
scripts/linux/install.sh           # install or update
```

The installer runs the host from the checkout and sets up:

- `extendo.service`, a systemd user service started with your graphical session (and on
  demand through D-Bus);
- the **Extendo** GNOME Shell extension (Quick Settings toggle);
- `extendo-host` and `extendo` launchers in `~/.local/bin`.

Log out and back in once so GNOME Shell loads the extension. Re-run the installer after
moving the checkout.

Upgrading from a build made before the rename ("Second Screen")? The installer detects it
and migrates it safely; see [docs/migration-to-extendo.md](docs/migration-to-extendo.md).

Use one or the other: a source install's `~/.config/systemd/user/extendo.service` overrides
the packaged service. Run `scripts/linux/install.sh --remove` before switching to the `.deb`
(the installer refuses to run while the package is installed).

## Android setup

1. Enable **Developer options** on the device, then turn on **USB debugging**.
2. Install the app with the device plugged in, either the release APK:

   ```bash
   adb install extendo-<version>.apk            # or /usr/share/extendo/extendo.apk from the .deb
   ```

   or a debug build from a checkout: `scripts/linux/build-android.sh --install`. Release and
   debug builds are signed with different keys, so switching between them needs an uninstall
   of the app first.

3. Accept the **Allow USB debugging** prompt on the device the first time.

## Quick start

1. Plug the device in over USB.
2. Extendo prepares the connection and opens the app; the device becomes a monitor to the
   right of your screens.
3. Arrange it once in **Settings › Displays**; Extendo remembers the position.

Over Wi-Fi:

1. Turn on **Quick Settings › Extendo › Wi-Fi** (or `extendo wifi on`).
2. In the app, tap **Pair Wi-Fi** and type the code GNOME shows. Next time the app connects by
   itself whenever both are on the same network.

On the device, press **Back** while streaming for the menu: connection info, stats, the touch
switch, pairing, disconnect and exit.
The small **FPS** button in the bottom-right corner shows or hides the stats overlay. You
can hide the button in the menu.

Turn the display off and on from **Quick Settings › Extendo**, or from a terminal:

```bash
extendo status
extendo off
extendo on
extendo auto-launch off   # do not open the app automatically
extendo wifi on|off       # accept paired devices over Wi-Fi
extendo touch on|off      # accept touch, pen and mouse input from the device
extendo forget            # revoke every paired device
```

## How it works

```
GNOME (Mutter virtual monitor) ─▶ PipeWire ─▶ GStreamer H.264/H.265 encoder
      ─▶ TCP 5000 via adb reverse (USB) or TLS 5001 (Wi-Fi) ─▶ Extendo app
      ─▶ MediaCodec decoder ─▶ full-screen surface
Extendo app touch/pen/mouse ─▶ same connection ─▶ Mutter RemoteDesktop input
```

- `extendo-host` asks Mutter for a virtual monitor sized from the device's handshake,
  captures it through PipeWire and encodes it with VA-API or x264.
- The Android app connects to `127.0.0.1:5000` on the device, which `adb reverse` forwards
  to the host over USB, then decodes and renders each frame.
- The GNOME extension and the `extendo` CLI only talk to the host over D-Bus
  (`io.github.evan00144.Extendo`).

Details: [hosts/linux/README.md](hosts/linux/README.md).

## Configuration

Settings are stored in `$XDG_CONFIG_HOME/extendo/config.json` (default
`~/.config/extendo/config.json`) and changed from Quick Settings or the `extendo` CLI:
`enabled`, `auto_launch`, `wifi`, `touch`, the paired devices and the saved monitor
arrangements.

Stream options (size limit, frame rate, bitrate, encoder, codec, cursor) are command-line options of
`extendo-host`; run `extendo-host --help`. To change them for the service, add a systemd
drop-in with `systemctl --user edit extendo.service`.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Quick Settings shows **Allow USB debugging** | Accept the prompt on the device; run `adb devices` to confirm it is `device`, not `unauthorized`. |
| **Waiting for device** while plugged in | Use a data-capable cable; check `adb devices`. |
| **Device connected** but no display | The app did not open: start **Extendo** on the device, or check the log. |
| Wi-Fi: the app says it can't reach the computer | Both must be on the same network. If `ufw` is on, run `sudo ufw allow 5001/tcp` (`extendo-host --check` reports it). |
| **The computer is locked** on the device | Unlock the computer; GNOME does not allow screen capture while locked. |
| Touch does nothing | Check **Allow touch input** in Quick Settings and **Touch input** in the app's Back menu. |
| The toggle is missing | Log out and back in after installing; check `gnome-extensions info extendo@evan00144.github.io`. |
| Anything else | `journalctl --user -u extendo -f` and `extendo-host --check`. |

## Development

```
apps/android/            Android app (Java, MediaCodec)
hosts/linux/extendo/     Linux host (Python, GStreamer, Mutter D-Bus APIs)
hosts/linux/gnome-extension/  GNOME Shell extension
hosts/linux/tests/       Unit tests
native/, scripts/*.ps1   Windows host and driver
assets/brand/            Logo and icon sources
docs/                    Design notes and test plans
```

Run the host from the checkout without installing (stop the service first; only one instance
can own the port and the D-Bus name):

```bash
systemctl --user stop extendo
cd hosts/linux
python3 -m extendo --check
python3 -m extendo -v
```

Tests:

```bash
python3 -m unittest discover -s hosts/linux/tests
python3 hosts/linux/tools/probe_client.py --seconds 10 --decode   # fake device against a running host
```

## Building

| Artifact | Command | Output |
| --- | --- | --- |
| Android debug APK | `scripts/linux/build-android.sh` | `apps/android/app/build/outputs/apk/debug/extendo-<version>-debug.apk` |
| Android release APK | `gradle -p apps/android :app:assembleRelease` | `apps/android/app/build/outputs/apk/release/extendo-<version>.apk` (unsigned unless signing is configured) |
| Debian package | `scripts/linux/build-deb.sh [--apk PATH]` | `dist/extendo_<version>_all.deb` |
| Full signed release | `scripts/linux/build-release.sh` | `dist/` with the APK, the `.deb` and `SHA256SUMS` (see [docs/releasing.md](docs/releasing.md)) |

The version comes from [version.json](version.json), which also holds the product
identifiers shared by the Android build, the host and the installer.

## Uninstall

Package install: `sudo apt remove extendo`. Running hosts stop when you log out.

Source install:

```bash
scripts/linux/install.sh --remove
```

This removes the service, the D-Bus activation file, the extension and the launchers.
Settings in `~/.config/extendo/` are kept; delete that directory to remove them too. Remove
the Android app from the device like any other app.

## Roadmap

Not implemented yet:

- Keyboard input from the device
- Support for desktops other than GNOME on Wayland

## Contributing

Issues and pull requests are welcome. Please keep changes focused, run the unit tests, and
describe how you tested runtime behaviour (device model, GNOME version, encoder).

## License

No license has been chosen yet. Until one is added, the code is not licensed for reuse.
