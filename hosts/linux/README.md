# Linux host (GNOME Wayland)

Creates a real extended monitor through Mutter's ScreenCast `RecordVirtual` API, captures it
from PipeWire, encodes H.264 with GStreamer, and serves the existing SSV1 protocol, so the
unchanged Android client works with it. No kernel module, root, or EDID hacks are needed.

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

```bash
sudo apt install gstreamer1.0-pipewire gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly adb
python3 -m secondscreen --check        # from hosts/linux
```

## Run

```bash
cd hosts/linux
python3 -m secondscreen                # keeps `adb reverse tcp:5000 tcp:5000` installed
```

Then open the Second Screen app on the tablet. The monitor appears in GNOME Settings ›
Displays, where it can be positioned like any other display.

| Option | Default | Meaning |
| --- | --- | --- |
| `--max-width/--max-height` | 1920×1200 | Upper bound; the tablet's aspect ratio is kept |
| `--width/--height` | — | Force an exact monitor size |
| `--fps` / `--bitrate` | 60 / 8000000 | Encoder target |
| `--encoder` | auto | `va` (hardware), `x264`, or auto (va → x264) |
| `--idr-interval-ms` | 250 | Keyframe interval (bounds recovery after loss) |
| `--refresh-ms` | 33 | Re-send the last frame while the desktop is idle |
| `--linger` | 15 | Seconds to keep the monitor after the tablet disconnects |
| `--cursor` | embedded | `hidden` to omit the pointer |
| `--no-adb` / `--adb-serial` | — | Skip or target `adb reverse` management |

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

- **Monitor position.** GNOME does not keep the arrangement of a virtual monitor: every new
  monitor (first connection, or after `--linger` expired) is placed by GNOME, sometimes left
  of everything, sometimes right of the last monitor. Arrange it in Settings → Displays; doing
  so while streaming is safe (the cursor stream that GNOME closes on reconfiguration is
  reopened, and the pipeline runs on the system clock rather than a PipeWire stream clock,
  which stalls during reconfiguration).
- The pointer moves at the source frame rate (up to `--fps`); `--cursor hidden` drops the
  second stream and records `RecordVirtual` directly.

## Tests

```bash
cd hosts/linux
python3 -m unittest discover -s tests                 # protocol, H.264, queue, sizing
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
