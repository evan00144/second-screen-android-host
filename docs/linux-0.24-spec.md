# Extendo 0.24 Specification: Touch Input, Bandwidth and UX

Status: draft for review · Target: Linux host + Android app 0.24.0 · Baseline: 0.23.0

## 1. Objective

Make the tablet usable as an input surface, not only a display, and make the stream cheaper
and smoother, especially on Wi-Fi:

1. **Touch input**: touch, stylus and mouse on the tablet control GNOME on the virtual monitor.
2. **Bandwidth**: an idle desktop costs (almost) nothing; keyframes only when needed.
3. **Stability**: the bitrate adapts to what the tablet actually receives, not only to the
   laptop's socket backlog.
4. **Efficiency**: H.265/HEVC when both sides support it.
5. **Smoothness**: find and remove the cap that holds motion at 30–42 fps.
6. **UX**: reachable pairing, an in-stream menu, clear connection state and messages.

## 2. Baseline (0.23.0, measured on the test setup)

| Item | Value |
| --- | --- |
| Host | Ubuntu 26.04, GNOME Shell 50.1 (Wayland), AMD VA-API (`vah264enc`, `vah265enc` present) |
| Tablet | Lenovo TB336FU, Android 16 (SDK 36), 1600x2560 panel at 90 Hz, MediaTek `c2.mtk.avc.decoder` and `c2.mtk.hevc.decoder` |
| Stream | 1920x1200, 60 fps target, 8 Mbps CBR, H.264 |
| Wi-Fi motion | 30–42 fps decoded, 0 dropped, send max ≤ 1.6 ms |
| Idle desktop | last frame re-encoded every 33 ms → ≈ 4 Mbps forever |
| Keyframes | every 250 ms (USB) / 1000 ms (Wi-Fi), even without any loss |
| Rate control | Wi-Fi only; input = kernel send queue (`TIOCOUTQ`) and send duration |
| Client → host after handshake | nothing (host only checks for EOF) |
| Mutter RemoteDesktop | API version 1, `SupportedDeviceTypes = 7` (keyboard, pointer, touchscreen); session methods include `NotifyTouchDown/Motion/Up(stream, slot, x, y)`, `NotifyPointerMotionAbsolute(stream, x, y)`, `NotifyPointerButton`, `NotifyPointerAxis`, clipboard and keymap calls |

## 3. Compatibility rules (apply to every item)

- The Android app also talks to the **Windows host** (`native/streamer`) and to **Linux 0.23**.
  Both ignore unknown handshake keys (Windows: `SkipValue()`; Linux: dict lookup).
- `protocol` stays `1`. New behaviour is negotiated, never assumed:
  - client hello adds `"features": [...]`, and lists decoders in preference order
    (`"decoder": ["h265", "h264"]`); `h264` is always present.
  - server hello adds `"features": [...]` with the subset it accepts.
  - Either side uses a feature only if **both** listed it.
- The host never sends new control types to a client that did not negotiate them. (The 0.23
  app ignores unknown control types anyway, but we do not rely on it.)
- An old app on the new host behaves exactly like 0.23 (refresh, keyframes, no input).

Feature names: `input` (touch/pointer packets), `report` (receiver reports),
`keyframe-request`, `input-state` (host tells the app whether input is accepted).

## 4. Protocol additions

### 4.1 Client → host packets

After the handshake the client may send SSV1 **control packets** (same 24-byte header,
length bit 31 set, `frame_id = 0`, `timestamp_us` = client `SystemClock.elapsedRealtimeNanos()/1000`).
Payload is `u32 type` followed by the body, little-endian. Max payload 256 bytes; anything
larger, a bad magic, or a video (non-control) packet from the client closes the session.
Unknown types are ignored.

| Type | Name | Body |
| --- | --- | --- |
| 16 | `TOUCH` | `u8 action` (0 down, 1 move, 2 up, 3 cancel-all), `u8 slot` (0–9), `u16 reserved`, `f32 x`, `f32 y` |
| 17 | `POINTER` | `u8 kind` (0 move, 1 button, 2 scroll), `u8 button` (1 left, 2 middle, 3 right), `u8 pressed`, `u8 reserved`, `f32 x`, `f32 y`, `f32 scroll_dx`, `f32 scroll_dy` |
| 32 | `KEYFRAME_REQUEST` | empty |
| 33 | `RECEIVER_REPORT` | `u64 last_received_id`, `u64 last_rendered_id`, `u32 received`, `u32 rendered`, `u32 dropped`, `u32 queue_depth`, `u32 decode_p50_us`, `u32 decode_max_us` (counters since the previous report) |

`x`/`y` are normalized to the **video content rectangle** (0.0–1.0, top-left origin), so the
app never needs to know the host's scale or the letterboxing.

A multi-pointer `MotionEvent` becomes several `TOUCH` packets written in one `write()`.

### 4.2 Host → client control packets

| Type | Name | Body |
| --- | --- | --- |
| 1 | `CURSOR` | unchanged |
| 2 | `INPUT_STATE` | `u32 flags` (bit 0 input accepted, bit 1 session locked) |

### 4.3 Host session loop

Today `ClientSession._stream` blocks in `queue.pop(timeout=0.25)` and only peeks the socket
for EOF. Input would wait up to 250 ms, and a TLS socket must not be read and written from two
threads at once (one OpenSSL `SSL` object). So the loop becomes single-threaded and
event-driven:

- `FrameQueue.push` signals an `os.eventfd`; the loop waits in `selectors` on
  `{socket readable, eventfd}` with a heartbeat timeout.
- On readable: read non-blocking into a buffer (for TLS also drain `sock.pending()`), parse
  complete packets, dispatch. EOF ends the session as today.
- Writes stay `sendall` on the same thread. A send that blocks still delays input by at most
  the send duration (≤ 2 ms measured); acceptable.

## 5. Work items

### W1. Idle refresh burst (bandwidth)

Why it exists: the Android decoder holds the newest frame until another one arrives, so the
host re-feeds the last captured buffer every `--refresh-ms`.

Change: refresh only as a short **burst** after the last real frame, then stop.

- New option `--refresh-count` (default `3`; `0` = unlimited, the 0.23 behaviour).
- After every real (damage) frame, re-feed up to `refresh-count` times at `--refresh-ms`
  intervals, cancelled by the next real frame.
- On attach of a new client (keyframe forced) also run one burst so the first picture shows.
- Spike first: with `KEY_LOW_LATENCY` on the MediaTek decoder, check how many trailing frames
  are needed for the last real frame to be shown (expect 1–2). Pick the default from that.

Acceptance: idle desktop drops to heartbeat traffic only (< 50 kbit/s) within 200 ms of the
last change; after typing one character in a terminal on the virtual monitor, the character is
visible on the tablet within one frame time of the burst (no "one frame behind").

### W2. Keyframes on demand

- When the client negotiated `keyframe-request`: periodic keyframes are replaced by a
  **safety interval of 10 s** on both transports. Keyframes are still forced on attach and on
  host-side queue drops (existing behaviour).
- The app sends `KEYFRAME_REQUEST` when `LatestFrameQueue` drops to the next IDR, when the
  decoder reports an error, or after a surface/decoder restart. The host rate-limits to one
  per 100 ms (existing `request_keyframe` limit).
- Old clients keep 250 ms / 1000 ms.

Acceptance: with no loss, ≤ 1 IDR per 10 s (stats `idr=`); recovery from a forced client drop
(debug button or test hook) visible within 150 ms on USB and 300 ms on Wi-Fi.

### W3. Receiver reports and better rate control

- The app sends `RECEIVER_REPORT` every 250 ms (only when negotiated).
- Host derives `in_flight = last_sent_id - last_rendered_id` and the render delay trend.
- `_RateController` input becomes: congested if `in_flight > max(4, fps/10)` frames for two
  consecutive reports, or the socket signal fires (kept as the fallback when there are no
  reports). Keep the existing steps (×0.7 down, ×1.15 up, floor `min_bitrate` 1.5 Mbps) and
  the start-up grace; expose the floor as `--min-bitrate`.
- Reports are also logged in the host stats line (`rx`, `render`, `in_flight`) on both
  transports. Adaptation stays Wi-Fi only.

Acceptance (needs `sudo tc` on the laptop's Wi-Fi interface: `tbf rate 4mbit`): bitrate
settles below the capacity within 3 s and in-flight stays ≤ 6 frames; after removing the
shaper it returns to the maximum within 15 s; no freeze longer than 300 ms.

### W4. H.265/HEVC

- App: add `h265` first in `decoder` only if `MediaCodecList` has a **hardware** HEVC decoder
  whose `VideoCapabilities` support 1920x1200 at a frame rate at least
  `min(60, hardware H.264 rate)`. (As built: the test tablet's MediaTek decoders both declare
  about 54 fps at 1920x1200, so a strict 60 fps test would rule out HEVC even though H.264 has
  the same declared limit. Comparing with H.264 keeps HEVC unless it is the weaker decoder.)
- Host: new `--codec auto|h264|h265` (default `auto` = h265 when the client lists it and
  `vah265enc` is available; x264 fallback stays H.264).
- Encoder `vah265enc` with the same CBR/low-latency settings as `vah264enc`
  (`b-frames=0`, `ref-frames=1`, `target-usage=7`, `cpb-size=kbps/4`).
- Bitstream handling generalised from `h264.py`: HEVC NAL type = `(byte0 >> 1) & 0x3f`;
  VPS/SPS/PPS = 32/33/34 cached and prepended to IRAP frames (types 16–21); IDR = 19/20.
- App: `VideoDecoder` picks the MIME from `codec`; keyframe detection per codec;
  parameter sets passed in-band (or as `csd-0` = VPS+SPS+PPS for HEVC).
- Bitrate defaults unchanged (8 Mbps), i.e. HEVC is spent on quality, not on lower bandwidth.
  The rate controller floor/ceiling are unchanged.

Acceptance: hello reports `"codec":"h265"` with the test tablet; text in a terminal at 1:1 is
visibly sharper or equal at the same bitrate; decoded fps not lower than H.264; Windows host
and `--codec h264` still work.

### W5. Find the frame-rate cap (measure first)

The panel runs at 90 Hz and the stream targets 60 fps, yet motion decodes at 30–42 fps. Do
not guess; add per-stage counters and find where frames disappear:

1. Host: source fps (damage) vs encoded vs sent, already logged. Add encode duration p50/max.
2. App: received vs queued vs submitted vs output vs rendered, plus decode time
   (`queueInputBuffer` → `onOutputBufferAvailable`) p50/max, reported via `RECEIVER_REPORT`.
3. Test scene: a window dragged in circles and a 60 fps video on the virtual monitor, USB and
   Wi-Fi, 30 s each.

Candidate causes to confirm or rule out: Mutter only producing frames on damage at < 60 Hz;
`setFrameRate(60, FIXED_SOURCE)` on a 90 Hz panel causing render pacing loss; decoder
throughput at 1920x1200; `LatestFrameQueue` drops. The fix depends on the finding and is
specified in a short addendum to this document before it is coded.

Finding so far (M0, from `MediaCodecInfo.VideoCapabilities`): `c2.mtk.avc.decoder` and
`c2.mtk.hevc.decoder` both declare 489600 blocks/s, about 54 fps at 1920x1200, with a
1920x1080@60 performance point. A bench decode of HEVC at 1080p ran at 79–174 fps, so the
declared figure is conservative and the decoder is not the cap by itself. The live per-stage
breakdown is still to be taken.

Acceptance: a written breakdown per stage for both scenes; after the fix, ≥ 55 fps decoded on
the dragged-window scene over USB and ≥ 50 fps over Wi-Fi, or a documented hardware limit.

#### Addendum: measured breakdown and fix (2026-12-22)

Test scene: a fullscreen GTK4 animation on the virtual monitor (paints every frame clock
tick), tablet over wireless adb (logged as USB) and over Wi-Fi TLS, H.265 via VA-API.

Stage breakdown before the fix (`max-framerate=60`): GTK painted 59 fps, Mutter delivered
about 46 fps to PipeWire, and every later stage matched the source (encoded = sent = received
= rendered, 0 drops). The loss is in Mutter: it skips a frame painted sooner than
1/max-framerate after the previous one, so frame-clock jitter costs about 30%. The
`max-framerate` caps also set the virtual monitor's refresh rate.

| `max-framerate` (monitor Hz) | GTK paint fps | captured / sent fps |
|---|---|---|
| 60 | 59 | ~46 |
| 75 | 74 | ~54 |
| 90 | 88 | 60–64 |
| 120 | 106 | ~78 (bitrate overshoot to 10.5 Mbps at an 8 Mbps target) |

At 78 fps the tablet still decoded every frame, above its declared 54 fps limit.

Fix (host): the virtual monitor runs at 1.5 × `--fps` (90 Hz for 60 fps, capped at 240);
`--capture-fps N` sets it directly (`--fps` ≤ N ≤ 240). The encoder target stays `--fps`.

Fix (app): the decode loop collected output only for 5 ms after each input, so a frame that
took longer was shown when the next input arrived, which made it one frame late. The last
frame before an idle period waited for a host refresh, so the measured decode max was 2–4 s.
The loop now polls the decoder (2 ms waits) while a submitted frame has no output yet (up to
250 ms). Measured with this change, the MediaTek decoder returned a frame with no further
input for 103–118 of 120 frames. The remaining frames needed one or two more inputs. The
decoders declare no `low-latency` feature, so this cannot be switched off. Decode p50 is now
11–16 ms, with a max of about 25–30 ms.

Result: 62–64 fps captured, sent and rendered over both wireless adb and Wi-Fi TLS, decode
p50 16 ms, and 0.00 Mbps when idle. Not yet measured on a real USB cable.

### W6. Touch, stylus and mouse input

#### Host: injection through Mutter RemoteDesktop

- A dedicated **input session**: `RemoteDesktop.CreateSession` → `ScreenCast.CreateSession`
  with `remote-desktop-session-id` → `RecordMonitor(connector)` with cursor hidden, no
  PipeWire consumer → `RemoteDesktop.Session.Start`. The stream object path is the `stream`
  argument for absolute events.
- Kept separate from the session that owns the virtual monitor, so losing it (GNOME closes
  streams on layout changes, or the user stops it from the panel) only disables input; it is
  recreated like the cursor stream is today.
- Mapping: `x * width`, `y * height` of the virtual monitor in the stream's coordinate space.
- Calls are async D-Bus (`Gio.DBusConnection.call` without waiting for the reply), on one
  connection, so ordering is kept and the session loop never blocks. Errors are logged rate-
  limited and turn input off for that session.
- Touch: `NotifyTouchDown/Motion/Up(slot)`; `cancel-all` lifts every active slot. When the
  session ends or input is disabled, all active slots are lifted (no stuck touches).
- Stylus (Android `TOOL_TYPE_STYLUS`): hover → `NotifyPointerMotionAbsolute`; contact → left
  button; primary stylus button held → right button. Eraser is treated as touch.
- Mouse on the tablet (`TOOL_TYPE_MOUSE`): absolute motion, buttons, scroll
  (as built: `NotifyPointerAxisDiscrete`, one step per Android scroll unit; a positive Android
  `AXIS_VSCROLL` scrolls up. Smooth `NotifyPointerAxis` worked in the spike but mouse wheels on
  Android report whole detents, which GNOME apps expect as discrete steps).
- Safety:
  - Input only from the session that currently owns the stream (newest client wins today).
  - Input is dropped while the GNOME session is locked (`org.gnome.ScreenSaver` `Active`),
    and `INPUT_STATE` tells the app.
  - Host setting `touch` (default on). D-Bus `SetTouch(b)` and property `Touch`; CLI
    `extendo touch on|off`; Quick Settings switch "Allow touch input".
- GNOME Shell extension: GNOME shows a remote-control indicator while a RemoteDesktop session
  runs. Extend `SharingIndicatorFilter` to hide it when every such session is ours (count
  exported like `Sessions`), and keep showing it for anyone else's session.

#### App

- An input layer above `SurfaceView` (same bounds as `AspectFitLayout`) converts
  `MotionEvent`s to normalized coordinates of the video content rectangle; touches that start
  in the letterbox bars are ignored; coordinates are clamped to 0–1.
- Pointer IDs map to slots 0–9; extra fingers beyond 10 are ignored. `ACTION_CANCEL` and
  losing focus send `cancel-all`.
- Moves are sent as they arrive (Android already batches to the display frame, 90 Hz here).
- Only sent when `input` was negotiated and `INPUT_STATE` says accepted; a toggle in the
  in-stream menu (W7) turns it off locally.
- Tap-to-toggle stats goes away (taps are now input); stats move to the menu.

#### Spike results (2026-12-22, GNOME Shell 50.1)

- Unconsumed `RecordMonitor(Meta-0)` linked to a RemoteDesktop session works: touch at stream
  (480, 300) arrived at (240, 150) in a GTK4 window fullscreen on the virtual monitor (scale
  2.0), so `stream` coordinates are **physical pixels** of the monitor. Two touch slots,
  absolute pointer motion, button and smooth scroll all arrived (touch source `touchscreen`).
- Indicator: the RemoteDesktop session gets one remote-access handle that GNOME's screen-
  sharing pill counts (`ScreenSharingIndicator._handles`); the linked ScreenCast session adds
  none. Counting the input session in `Sessions` lets the existing filter hide it.
- On-screen keyboard: GNOME only auto-opens it in seat *touch mode*, which is off while a
  touchpad/mouse is present. No action needed on laptops; it would open on the focused
  window's monitor otherwise.

#### Spike plan (kept for reference)

1. Touch through an unconsumed `RecordMonitor` input session lands on the virtual monitor
   at the right place, including with display scaling ≠ 100 %.
2. Which indicator GNOME 50.1 shows, and how to filter it.
3. Whether GNOME's on-screen keyboard pops up on touch, and on which monitor. If it shows on
   the laptop's screen, decide: suppress for our device, or keep (it lets you type from the
   tablet). Default proposal: keep GNOME's behaviour, revisit after use.
4. Fallback if 1 fails: link the RemoteDesktop session to the existing cursor
   (`RecordMonitor`) session.

Acceptance: tap activates buttons; dragging a window follows the finger; two-finger scroll in
Files and Firefox; pinch-zoom in Image Viewer; long-press gives a context menu where GTK
supports it; stylus hover moves the pointer and the barrel button right-clicks; no stuck
touch after pulling the cable or killing the app mid-drag; input ignored on the lock screen;
the panel indicator stays hidden for our session only.

### W7. UX

1. **Status screen** (not streaming): the actions row (RECONNECT, PAIR WI-FI) is visible in
   every non-streaming state, including "Connecting…". Status text says what is being tried:
   "Connecting over USB…", "Connecting to evan-laptop over Wi-Fi…".
2. **In-stream menu**: Android Back (the system gesture still works in immersive mode) opens a
   small overlay sheet instead of leaving the app:
   - connection line: transport, host name, codec, resolution, bitrate;
   - Show stats (toggle); Touch input (toggle, persisted);
   - Pair another computer / Forget this computer;
   - Disconnect (stops reconnecting until RECONNECT) and Exit.
   Back again closes the sheet.
3. **Connection toast**: on connect and on every USB↔Wi-Fi switch, a 2 s overlay
   "Connected over Wi-Fi to evan-laptop" (no interaction, does not block input).
4. **Clear disconnect messages**: when the socket closes, show "Connection lost,
   reconnecting…" instead of "H.264 decoder stopped" (today the interrupt marks the decoder as
   failed). Real decoder errors keep their message.
5. **Firewall hint**: if Wi-Fi connects time out while mDNS sees the host, the app shows
   "Can't reach <host> on port 5001. If a firewall is on, run: sudo ufw allow 5001/tcp".
   `extendo --check` reports when `ufw` is active and Wi-Fi is on.
6. **Pairing notification** gets a "Cancel" action that calls `CancelPairing`.
7. **Quick Settings**: "Allow touch input" switch (W6); subtitle keeps "(Wi-Fi)".

## 6. Non-goals (this round)

- QR-code pairing: needs a QR encoder in the extension and camera + barcode library in the
  app (the app has no third-party dependencies today). The typed code works; revisit later.
- Forwarding the tablet's keyboard, clipboard sync (RemoteDesktop supports both; good next
  step after input lands).
- Audio, multiple tablets at once, Wi-Fi Direct, IPv6 mDNS.
- Input on the Windows host.

## 7. Order of work and milestones

| # | Milestone | Contains | Verify |
| --- | --- | --- | --- |
| M0 | Measure + spikes | W5 counters, W1 hold-back spike, W6 spike | numbers and decisions written into this doc |
| M1 | Protocol plumbing | features, client→host packets, event-driven loop, `KEYFRAME_REQUEST`, `RECEIVER_REPORT`, `INPUT_STATE` | unit tests; old app on new host; new app on 0.23 host |
| M2 | Bandwidth/stability | W1, W2, W3 | idle traffic, IDR count, `tc` test |
| M3 | Input | W6 host + app + extension | acceptance list in W6 |
| M4 | HEVC | W4 | acceptance in W4 |
| M5 | Frame rate | W5 fix (addendum) | ≥ 55/50 fps |
| M6 | UX | W7 | manual walkthrough on the tablet |
| M7 | Release 0.24.0 | docs, CHANGELOG, signed APK + deb | install over 0.23 |

Each milestone ends with: host unit tests green, release APK installed on the tablet, a
30-minute soak on Wi-Fi without freeze or reconnect, and a commit on a feature branch.

## 8. Tests

- Host unit tests: client packet parser (valid, truncated, oversized, unknown type), feature
  negotiation (old/new client), event-driven loop with fake socket (input latency < 5 ms with
  an idle queue), refresh burst scheduling, keyframe safety interval, rate controller with
  reports, HEVC NAL parsing and parameter-set prepend, input mapping and slot release.
- App: pure-Java checks runnable with `javac` like `Spake2.selfTest()` for the packet encoder,
  coordinate mapping (letterbox cases) and HEVC NAL detection.
- Manual/device: acceptance lists above, plus a real USB cable test of the USB↔Wi-Fi handoff
  (still open from 0.23).

## 9. Risks

| Risk | Mitigation |
| --- | --- |
| Unconsumed input stream does not map touch | Spike; fallback to the cursor session |
| RemoteDesktop indicator cannot be filtered | Accept it visibly, document; it also gives the user a stop button |
| On-screen keyboard appears on the laptop | Spike decides; suppression via extension if needed |
| Refresh burst too short on some decoders | `--refresh-count` option; default from the spike; 0 restores 0.23 |
| HEVC decoder present but slow/buggy on other tablets | Hardware-only + capability check; `--codec h264` on the host |
| Event loop change regresses USB stability | Keep the old loop behind a flag until M2 soak passes |
