# Extendo Linux host (GNOME Wayland)

`extendo-host` creates a real extended monitor through Mutter's ScreenCast `RecordVirtual` API, captures it
from PipeWire, encodes H.264 with GStreamer, and serves the existing SSV1 protocol, so the
Extendo Android app works with it. No kernel module, root, or EDID hacks are needed.

```
RecordVirtual (owns the monitor) ─▶ pipewiresrc ─▶ fakesink        (kept connected, frames dropped)
RecordMonitor(Meta-N, cursor embedded) ─▶ pipewiresrc (DMA-BUF) ─▶ appsink ┐
                     idle refresh (re-push last buffer) ─▶ appsrc ─▶ vapostproc ─▶ vah264enc ─▶ SSV1/TCP ─▶ adb reverse ─▶ tablet
                                                                 └─(fallback)─▶ videoconvert ─▶ x264enc ─┘
```

Capture and encode are bridged in Python so the last frame can be re-fed while the desktop
is idle (Mutter only sends frames on damage, and Android decoders hold back the newest frame
until another one arrives). Re-feeding is a buffer reference, not a copy; on the VA path the
capture caps are restricted to the DMA-BUF formats/modifiers `vapostproc` imports, so frames
stay in GPU memory end to end.

Frames are captured from a second ScreenCast session that records the virtual monitor with
`RecordMonitor`: on GNOME 50 the pointer is never drawn into `RecordVirtual` frames and
pointer-only motion produces no frame there
([mutter#2142](https://gitlab.gnome.org/GNOME/mutter/-/issues/2142)). `RecordMonitor` embeds
the cursor and repaints on pointer motion. The `RecordVirtual` stream stays connected to a
`fakesink` (DMA-BUF, so each frame is only a GPU blit) and uses the embedded cursor mode;
without that consumer, or with its cursor hidden, Mutter stops drawing the pointer on the
monitor. If the second stream cannot be opened the host falls back to `RecordVirtual`
without a cursor and logs a warning.

## Requirements

- GNOME on Wayland with Mutter ScreenCast API v4+ (GNOME 44 or newer)
- Python 3.10+, PyGObject, GStreamer 1.22+ with `pipewiresrc`
- Encoder: `gstreamer1.0-plugins-bad` (VA-API, recommended on AMD/Intel) or
  `gstreamer1.0-plugins-ugly` (x264 software fallback)
- `adb` with USB debugging authorized on the tablet
- Wi-Fi (optional): `openssl` (creates the host's TLS certificate) and `avahi-daemon`
  (announces the host on the LAN; without it, enter the computer's address in the app)

```bash
sudo apt install gstreamer1.0-pipewire gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly adb openssl avahi-daemon
python3 -m extendo --check            # from hosts/linux
```

## Install (recommended)

```bash
scripts/linux/install.sh --check       # from the repo root: preflight only, changes nothing
scripts/linux/install.sh               # install or update; --remove to uninstall
```

This installs a systemd user service (`extendo.service`, started with the graphical
session and D-Bus activated), the GNOME Quick Settings toggle (extension
`extendo@evan00144.github.io`), and the `extendo-host` / `extendo` launchers in `~/.local/bin`. Log out and back in once so
GNOME Shell loads the new extension (Wayland cannot load it into a running session).

- **Quick Settings › Extendo** connects/disconnects the display; the subtitle shows the state
  (*Waiting for device*, *Allow USB debugging*, *Device connected*, *Connecting…*,
  *Display connected*). The menu has *Connect/Disconnect display* and *Open the app when
  plugged in*.
- Nothing appears in Displays until a tablet actually streams. The daemon follows
  `adb track-devices` (events, no polling): plugging the tablet in installs `adb reverse` and,
  if enabled, wakes the tablet and opens the app (skipped when it is already in front).
- Unplugging removes the monitor at once; closing only the app keeps it for `--linger`
  seconds (default 10) so switching apps on the tablet does not reshuffle the desktop.
- Settings live in `$XDG_CONFIG_HOME/extendo/config.json` (default `~/.config`); settings from a
  pre-rename build (`~/.config/second-screen/config.json`) are imported once and left in place.
  Logs: `journalctl --user -u extendo -f`.
- Upgrading a pre-rename dev install: see `docs/migration-to-extendo.md`.

D-Bus interface (`io.github.evan00144.Extendo` at `/io/github/evan00144/Extendo`): methods
`SetEnabled(b)`, `SetAutoLaunch(b)`, `SetWifi(b)`, `SetTouch(b)`, `ForgetDevices()`,
`CancelPairing()`; properties `Enabled`, `AutoLaunch`, `Wifi`, `Touch`, `State`
(`off|waiting|unauthorized|connected|streaming|error`), `Device`, `Detail`, `Transport`
(`usb|wifi` while streaming), `Input` (`on|off|locked|unavailable`, empty while nothing
streams with input), `PairingCode`, `PairingDevice`, `PairedDevices`, `Sessions`.
The `extendo` CLI wraps it:

```bash
extendo status | on | off | auto-launch on|off | wifi on|off | touch on|off | forget
gdbus call --session -d io.github.evan00144.Extendo -o /io/github/evan00144/Extendo \
    -m io.github.evan00144.Extendo.SetEnabled false
```

## Wi-Fi

USB stays the default and preferred link; Wi-Fi is opt-in and only accepts tablets paired
with this computer.

1. Turn it on: Quick Settings › Extendo › *Wi-Fi*, or `extendo wifi on`. The host listens on
   TCP **5001** (TLS) and announces `_extendo._tcp` over mDNS. Allow the port if a firewall
   is active: `sudo ufw allow 5001/tcp`.
2. On the tablet tap **PAIR WI-FI**, pick the computer (or enter its address). GNOME shows a
   6-digit code in a notification (also `extendo status`); type it on the tablet. The code
   lasts 2 minutes and allows 3 attempts; *Cancel* on the notification (or *Cancel pairing*
   in Quick Settings) voids it.
3. From then on the app connects by itself: USB first, then the paired computer over Wi-Fi.
   Plugging in the cable while on Wi-Fi switches to USB within about two seconds; unplugging
   falls back to Wi-Fi immediately.

Security: the host's self-signed certificate (`~/.config/extendo/tls/`) is pinned by the
tablet at pairing time. The code is never sent; both sides run SPAKE2 bound to that
certificate, so a wrong code or a man in the middle fails the exchange. Each paired tablet
gets a random token, of which the host stores only a hash. `extendo forget` (or *Forget paired
devices* in Quick Settings) revokes every token.

Stability on Wi-Fi: the app holds a low-latency Wi-Fi lock while streaming (keeps the radio
out of power save), packets are marked DSCP CS5, keyframes come every
`--lan-idr-interval-ms` (1000 ms; USB uses 250), and the bitrate steps down when the socket
backs up and recovers once it drains.

## Touch, pen and mouse input

The tablet's fingers (up to 10), stylus and a mouse attached to the tablet drive the extended
display through a Mutter RemoteDesktop session linked to the virtual monitor, so coordinates
land exactly on it. Taps and drags act like a touchscreen; a stylus moves the pointer when
hovering, clicks on contact and right-clicks with its side button; a mouse wheel scrolls.

- Input is dropped while the session is locked, and the app shows *Touch paused*.
- Turn it off with *Allow touch input* in Quick Settings or `extendo touch off`; the app has
  its own *Touch input* switch in its Back menu.
- GNOME's remote-control indicator is hidden while only Extendo's session is running.

## Run manually

```bash
systemctl --user stop extendo         # only one instance can own the port and D-Bus name
cd hosts/linux
python3 -m extendo                    # what extendo-host runs
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--max-width/--max-height` | 1920×1200 | Upper bound; the tablet's aspect ratio is kept |
| `--width/--height` | — | Force an exact monitor size |
| `--fps` / `--bitrate` | 60 / 8000000 | Encoder target |
| `--encoder` | auto | `va` (hardware), `x264`, or auto (va → x264) |
| `--codec` | auto | `h264`, `h265`, or auto (the tablet's preference when a VA H.265 encoder exists) |
| `--capture-fps` | 1.5 × `--fps` | Virtual monitor refresh rate (`--fps`–240). Mutter skips frames painted too soon after the last one, so a higher rate than the target keeps motion near `--fps` |
| `--idr-interval-ms` | 250 | Keyframe interval (bounds recovery after loss) |
| `--refresh-ms` | 33 | Delay before re-sending the last frame after a change |
| `--refresh-count` | 3 | How many times to re-send it; 0 keeps re-sending while idle |
| `--min-bitrate` | 1500000 | Lowest bitrate the Wi-Fi rate control may choose |
| `--linger` | 10 | Seconds to keep the monitor after the app closes (unplugging removes it at once) |
| `--cursor` | embedded | `hidden` to omit the pointer |
| `--no-adb` / `--adb-serial` | — | Skip adb handling, or only use one device |
| `--lan-port` | 5001 | TLS port for paired tablets on Wi-Fi (used only when Wi-Fi is on) |
| `--lan-idr-interval-ms` | 1000 | Keyframe interval for Wi-Fi clients |
| `--no-dbus` | — | Do not export the control interface |

`kill -USR1 <pid>` prints every thread's stack to the log for diagnosis.

## Behaviour

- The virtual monitor is created on the first connection, sized from the tablet's handshake,
  and kept for `--linger` seconds so quick reconnects do not reshuffle the desktop.
- The handshake reply carries the geometry actually negotiated with Mutter.
- Every stream starts with an IDR carrying SPS/PPS; when the socket cannot keep up, frames
  are dropped up to the next IDR (never a P-frame with a missing reference) and a keyframe
  is requested immediately.
- The newest client replaces an older one; silent or malformed handshakes are dropped after 5 s.
- Damage-driven capture: an idle desktop costs only re-encoding the last frame every
  `--refresh-ms` (≈4 Mbps at 1920x1200 with the default keyframe interval). Stats show it as
  `source N fps (+M refresh)`.

- **Monitor position.** GNOME does not keep an arrangement for virtual monitors, so the host
  does: whenever the layout changes while the monitor exists, it is saved per set of physical
  monitors and monitor size, and restored (as a temporary config) the moment the monitor
  appears, before the cursor stream opens. Arrange it once in Settings → Displays; doing so
  while streaming is safe (the cursor stream that GNOME closes on reconfiguration is reopened,
  and the pipeline runs on the system clock rather than a PipeWire stream clock, which stalls
  during reconfiguration).
- The pointer moves at the source frame rate (up to `--fps`); `--cursor hidden` drops the
  second stream and records `RecordVirtual` directly.

## Tests

```bash
cd hosts/linux
python3 -m unittest discover -s tests                 # protocol, H.264, queue, sizing, layout, adb, branding
python3 tools/probe_client.py --seconds 10 --decode   # live: fake tablet against a running host
```

## Known issues

- **GNOME Shell crash when the monitor disappears during a window drag.** Ubuntu's
  Tiling Assistant extension caches the monitor index while a window is being dragged; if the
  virtual monitor is removed mid-drag, Mutter hits a fatal assertion
  (`meta_window_get_work_area_for_logical_monitor`) and the whole Wayland session restarts.
  Observed on GNOME Shell 50.1. Avoid stopping the host (or letting `--linger` expire) while
  dragging a window, or disable the extension:
  `gnome-extensions disable tiling-assistant@ubuntu.com`.
- `pipewiresrc keepalive-time` does not re-send frames here, hence the host-side refresh.
  The host also forces an IDR at least every `--idr-interval-ms` of wall-clock time, so
  recovery after loss stays bounded regardless of frame rate.
- Once, after a client was replaced and the monitor lingered out, the first SIGINT was ignored
  (a second one stopped the host); not reproduced since. `kill -USR1 <pid>` dumps stacks if seen.
