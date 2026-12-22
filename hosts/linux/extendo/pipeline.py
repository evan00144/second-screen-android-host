"""Virtual monitor capture and low-latency H.264/H.265 encoding with GStreamer.

    pipewiresrc (keepalive = idle refresh)
      -> valve (closed while no client: no encoder work)
      -> leaky queue (1 buffer: always encode the newest frame)
      -> [vapostproc -> vah264enc | vah265enc]  or  [videoconvert -> x264enc]
      -> appsink

The VA-API path accepts DMA-BUF from Mutter, so frames stay on the GPU from
compositor to encoder. x264 is the software fallback.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from gi.repository import GLib, Gst

from .h264 import ParameterSetCache
from .mutter import MutterUnavailable, VirtualMonitor

log = logging.getLogger(__name__)

CLOCK_TIME_NONE = (1 << 64) - 1
ENCODER_ORDER = ("va", "x264")


@dataclass(frozen=True)
class EncodeSettings:
    width: int
    height: int
    fps: int = 60
    # Virtual monitor refresh rate requested from Mutter (0 = auto, 1.5 x fps). Mutter
    # skips any frame painted sooner than 1/max-framerate after the previous one, so with
    # max-framerate = fps paint jitter costs a quarter of the frames (46 of 60 measured);
    # 1.5 x keeps the stream at the target rate.
    capture_fps: int = 0
    bitrate: int = 8_000_000
    idr_interval_ms: int = 250
    refresh_ms: int = 33
    # After each captured frame, re-feed it this many times (0 = keep re-feeding while
    # idle, the 0.23 behaviour). The repeats let CBR refine a frame that was coded
    # coarsely, and flush the last frame out of 0.23 apps, which only collect decoder
    # output when the next frame arrives.
    refresh_count: int = 3
    cursor_mode: str = "embedded"
    codec: str = "h264"

    @property
    def monitor_fps(self) -> int:
        return self.capture_fps or min(240, (self.fps * 3 + 1) // 2)

    @property
    def key_int_max(self) -> int:
        return max(1, round(self.fps * self.idr_interval_ms / 1000))


@dataclass
class EncodedFrame:
    frame_id: int
    timestamp_us: int
    data: bytes
    idr: bool


class PipelineError(RuntimeError):
    pass


VA_ELEMENTS = {"h264": "vah264enc", "h265": "vah265enc"}


def available_encoders(codec: str = "h264") -> list[str]:
    """Encoders installed for the codec (HEVC is VA-API only; x264 is H.264 only)."""
    found = []
    if Gst.ElementFactory.find(VA_ELEMENTS[codec]) and Gst.ElementFactory.find("vapostproc"):
        found.append("va")
    if codec == "h264" and Gst.ElementFactory.find("x264enc"):
        found.append("x264")
    return found


def _make(factory: str, name: Optional[str] = None, **props) -> Gst.Element:
    element = Gst.ElementFactory.make(factory, name)
    if element is None:
        raise PipelineError(f"GStreamer element '{factory}' is not installed")
    for key, value in props.items():
        key = key.replace("_", "-")
        if element.find_property(key) is None:
            log.debug("%s has no property %s; skipped", factory, key)
            continue
        if isinstance(value, str):
            Gst.util_set_object_arg(element, key, value)
        else:
            element.set_property(key, value)
    return element


def _va_dmabuf_caps(size: str, rate: str) -> Optional[Gst.Caps]:
    """DMA-BUF capture caps restricted to formats/modifiers vapostproc can import."""
    factory = Gst.ElementFactory.find("vapostproc")
    if factory is None:
        return None
    for template in factory.get_static_pad_templates():
        if template.direction == Gst.PadDirection.SINK:
            wanted = Gst.Caps.from_string(
                f"video/x-raw(memory:DMABuf),format=DMA_DRM,{size},{rate}")
            caps = template.get_caps().intersect(wanted)
            return None if caps.is_empty() else caps
    return None


def _caps(text: str) -> Gst.Element:
    return _make("capsfilter", caps=Gst.Caps.from_string(text))


def _monotonic_us() -> int:
    return time.monotonic_ns() // 1000


class DisplayPipeline:
    """A virtual monitor plus its encoder. Lives across client reconnects."""

    def __init__(self, settings: EncodeSettings, encoder: str,
                 on_failure: Callable[[str], None],
                 on_monitor_ready: Optional[Callable[[str], None]] = None) -> None:
        self.settings = settings
        self.encoder = encoder
        self._on_failure = on_failure
        self._monitor = VirtualMonitor(settings.cursor_mode, on_closed=self._monitor_closed,
                                       on_cursor_closed=self._cursor_stream_closed,
                                       on_monitor_ready=on_monitor_ready)
        self._pipeline: Optional[Gst.Pipeline] = None
        self._valve: Optional[Gst.Element] = None
        self._keepalive: list[Gst.Element] = []
        self._capture: list[Gst.Element] = []
        self._feed: Optional[Gst.Element] = None
        self._feed_lock = threading.Lock()
        self._last_raw: Optional[Gst.Buffer] = None
        self._feed_caps: Optional[Gst.Caps] = None
        self._last_feed_ns = 0
        self._refresh_left = 0
        self._refresh_stop = threading.Event()
        self._refresh_thread: Optional[threading.Thread] = None
        self._sink: Optional[Gst.Element] = None
        self._bus_watch: Optional[int] = None
        self._lock = threading.Lock()
        self._consumer: Optional[Callable[[EncodedFrame], None]] = None
        self._parameter_sets = ParameterSetCache(settings.codec)
        self._first_frame = threading.Event()
        self._next_frame_id = 1
        self._last_keyframe_request = 0.0
        # Encoders run without B-frames, so output order equals input order and a
        # FIFO pairs them; encoders re-base PTS, so PTS cannot be used as a key.
        self._last_idr_ns = 0
        self._enqueue_times: collections.deque[int] = collections.deque(maxlen=16)
        self.failed: Optional[str] = None
        self.width = settings.width
        self.height = settings.height
        self.stats = PipelineStats()
        # Per-transport tuning, changed by the client session while streaming.
        self.idr_interval_ms = settings.idr_interval_ms
        self.bitrate = settings.bitrate

    # ----- lifecycle -------------------------------------------------------

    def start(self, timeout_s: float = 6.0) -> None:
        try:
            node_id = self._monitor.start()
        except GLib.Error as error:
            # Not the encoder's fault: never let DisplayManager mark encoders broken.
            self._monitor.stop()
            if "inhibited" in error.message:
                # gnome-shell refuses screen sharing while the session is locked.
                raise MutterUnavailable("The computer is locked. Unlock it to show the display.",
                                        transient=True) from None
            raise MutterUnavailable(f"Mutter could not create the virtual monitor: {error.message}",
                                    transient=True) from None
        try:
            self._build()
            if self._monitor.wants_cursor_stream:
                # The RecordVirtual stream has to be consumed for Mutter to create the
                # monitor (and to draw the cursor on it); frames are captured from the
                # RecordMonitor stream, which is the one that embeds the cursor.
                self._keepalive = self._add_branch(self._keepalive_branch(node_id))
                self._pipeline.set_state(Gst.State.PLAYING)
                capture_node = self._monitor.start_cursor_stream()
                if capture_node is None:
                    self._remove_branch(self._keepalive)
                    self._keepalive = []
                    capture_node = node_id
                self._capture = self._add_branch(self._capture_branch(capture_node), sync=True)
            else:
                self._capture = self._add_branch(self._capture_branch(node_id))
            self._pipeline.set_state(Gst.State.PLAYING)
            if self.settings.refresh_ms > 0:
                self._refresh_thread = threading.Thread(
                    target=self._refresh_loop, name="idle-refresh", daemon=True)
                self._refresh_thread.start()
            if not self._first_frame.wait(timeout_s):
                raise PipelineError(self.failed or f"{self.encoder}: no encoded frame within {timeout_s:.0f}s")
            if not self._monitor.wants_cursor_stream:
                self._monitor.find_connector()  # runs the layout hook in hidden mode
            if self.failed:
                raise PipelineError(self.failed)
            self._valve.set_property("drop", self._consumer is None)
        except Exception:
            self.stop()
            raise
        log.info("display %dx%d@%d (monitor %d Hz) streaming %s with %s (keyframe at least every "
                 "%d frames, refresh %d ms x %s)", self.width, self.height, self.settings.fps,
                 self.settings.monitor_fps, self.codec, self.encoder,
                 self.settings.key_int_max, self.settings.refresh_ms,
                 self.settings.refresh_count or "unlimited")

    def stop(self) -> None:
        pipeline, self._pipeline = self._pipeline, None
        self._refresh_stop.set()
        if self._refresh_thread is not None and self._refresh_thread is not threading.current_thread():
            self._refresh_thread.join(timeout=1.0)
        with self._feed_lock:
            self._last_raw = None
        if pipeline is not None:
            if self._bus_watch is not None:
                GLib.source_remove(self._bus_watch)
                self._bus_watch = None
            pipeline.set_state(Gst.State.NULL)
        self._monitor.stop()

    @property
    def codec(self) -> str:
        return self.settings.codec

    @property
    def connector(self) -> Optional[str]:
        return self._monitor.connector

    @property
    def alive(self) -> bool:
        return self._pipeline is not None and self.failed is None and not self._monitor.closed

    # ----- client attachment ----------------------------------------------

    def attach(self, consumer: Callable[[EncodedFrame], None]) -> None:
        with self._lock:
            self._consumer = consumer
        self._valve.set_property("drop", False)
        self.request_keyframe(force=True)

    def detach(self, consumer: Callable[[EncodedFrame], None]) -> None:
        with self._lock:
            if self._consumer is not consumer:
                return
            self._consumer = None
        if self._valve is not None:
            self._valve.set_property("drop", True)

    def request_keyframe(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_keyframe_request < 0.1:
            return
        self._last_keyframe_request = now
        sink = self._sink
        if sink is None:
            return
        structure = Gst.Structure.new_from_string(
            f"GstForceKeyUnit, running-time=(guint64){CLOCK_TIME_NONE}, "
            "all-headers=(boolean)true, count=(uint)0")
        sink.get_static_pad("sink").push_event(
            Gst.Event.new_custom(Gst.EventType.CUSTOM_UPSTREAM, structure))
        # The keyframe comes with the next encoded frame; on an idle desktop there is
        # none, so feed the last capture again.
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        with self._feed_lock:
            # Due refresh_ms after the last feed: no extra frame while frames flow.
            self._refresh_left = max(self._refresh_left, self.settings.refresh_count, 1)

    def set_bitrate(self, bitrate: int) -> None:
        """Retarget the encoder while it runs (both encoders accept this in PLAYING)."""
        if bitrate == self.bitrate:
            return
        self.bitrate = bitrate
        pipeline = self._pipeline
        encoder = pipeline.get_by_name("encoder") if pipeline is not None else None
        if encoder is None:
            return
        kbps = max(100, bitrate // 1000)
        encoder.set_property("bitrate", kbps)
        if self.encoder == "va":
            encoder.set_property("cpb-size", max(1, kbps // 4))

    # ----- construction ----------------------------------------------------

    def _capture_caps(self, dmabuf_only: bool = False) -> Gst.Caps:
        s = self.settings
        size = f"width={s.width},height={s.height}"
        rate = f"max-framerate={s.monitor_fps}/1"
        caps = Gst.Caps.from_string(f"video/x-raw,{size},{rate}")
        if self.encoder == "va" or dmabuf_only:
            dmabuf = _va_dmabuf_caps(size, rate)
            if dmabuf is not None:
                dmabuf.append(caps)
                caps = dmabuf
        return caps

    def _keepalive_branch(self, node_id: int) -> list[Gst.Element]:
        # Takes the RecordVirtual frames and drops them at once. DMA-BUF is offered
        # first so Mutter does a GPU blit rather than a CPU copy per frame.
        return [
            _make("pipewiresrc", "virtual-source", path=str(node_id)),
            _make("capsfilter", caps=self._capture_caps(dmabuf_only=True)),
            _make("fakesink", "virtual-sink", sync=False, enable_last_sample=False,
                  **{"async": False}),
        ]

    def _capture_branch(self, node_id: int) -> list[Gst.Element]:
        # Capture and encode are bridged through appsink/appsrc so the host can re-feed
        # the last frame while the desktop is idle: Mutter only produces frames on
        # damage and pipewiresrc's keepalive does not fire reliably. Re-feeding also
        # flushes the frame Android decoders hold back.
        #
        # The bridge sits *after* colour conversion. Mutter does not paint the next
        # frame until its PipeWire buffer comes back, so the capture branch converts
        # (GPU copy on VA) and releases it at once; only our converted buffer is kept
        # for refresh, and each real frame is converted exactly once.
        source = _make("pipewiresrc", "source", path=str(node_id), do_timestamp=True)
        source.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_source_buffer)
        source_caps = _make("capsfilter", caps=self._capture_caps())
        # async=false: the two branches are only joined in Python, so neither sink
        # may hold the pipeline in PAUSED waiting for a preroll buffer.
        capture = _make("appsink", "capture", emit_signals=True, sync=False, max_buffers=1,
                        drop=True, enable_last_sample=False, **{"async": False})
        capture.connect("new-sample", self._on_capture)
        if self.encoder == "va":
            convert = [
                _make("vapostproc"),
                _caps("video/x-raw(memory:VAMemory),format=NV12"),
            ]
        else:
            threads = max(2, min(8, (os.cpu_count() or 4) // 2))
            convert = [
                _make("videoconvert", n_threads=threads),
                _caps("video/x-raw,format=I420"),
            ]
        return [source, source_caps, *convert, capture]

    def _add_branch(self, branch: list[Gst.Element], sync: bool = False) -> list[Gst.Element]:
        for element in branch:
            self._pipeline.add(element)
        for upstream, downstream in zip(branch, branch[1:]):
            if not upstream.link(downstream):
                raise PipelineError(
                    f"{self.encoder}: cannot link {upstream.get_name()} -> {downstream.get_name()}")
        if sync:
            for element in reversed(branch):
                element.sync_state_with_parent()
        return branch

    def _remove_branch(self, branch: list[Gst.Element]) -> None:
        for element in branch:
            element.set_state(Gst.State.NULL)
            self._pipeline.remove(element)

    def _build(self) -> None:
        """Create the pipeline with the encode branch; capture branches are added later."""
        s = self.settings
        pipeline = Gst.Pipeline.new("extendo")
        # pipewiresrc offers its stream clock, but capture branches are swapped at
        # runtime (and Mutter re-creates streams on monitor reconfiguration), so the
        # pipeline must not depend on a clock owned by one of them.
        pipeline.use_clock(Gst.SystemClock.obtain())
        self._pipeline = pipeline
        feed = _make("appsrc", "feed", is_live=True, format="time", do_timestamp=True,
                     block=False, max_buffers=1, leaky_type="downstream")
        valve = _make("valve", "gate", drop=False)
        queue = _make("queue", "latest", leaky="downstream", max_size_buffers=1,
                      max_size_bytes=0, max_size_time=0)

        kbps = max(100, s.bitrate // 1000)
        if self.encoder == "va":
            chain = [
                _make(VA_ELEMENTS[s.codec], "encoder", rate_control="cbr", bitrate=kbps,
                      key_int_max=s.key_int_max, b_frames=0, ref_frames=1,
                      target_usage=7, aud=False, cpb_size=max(1, kbps // 4)),
            ]
        elif self.encoder == "x264" and s.codec == "h264":
            threads = max(2, min(8, (os.cpu_count() or 4) // 2))
            chain = [
                _make("x264enc", "encoder", tune="zerolatency", speed_preset="ultrafast",
                      bitrate=kbps, key_int_max=s.key_int_max, bframes=0, aud=False,
                      byte_stream=True, threads=threads, sliced_threads=True,
                      vbv_buf_capacity=250, insert_vui=True),
            ]
        else:
            raise PipelineError(f"no {self.encoder!r} encoder for {s.codec}")
        caps_name = "video/x-h265" if s.codec == "h265" else "video/x-h264"
        encoded_caps = _caps(f"{caps_name},stream-format=byte-stream,alignment=au")
        sink = _make("appsink", "sink", emit_signals=True, sync=False, max_buffers=8,
                     drop=False, enable_last_sample=False, **{"async": False})

        self._add_branch([feed, valve, queue, *chain, encoded_caps, sink])
        queue.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_encoder_input)
        sink.connect("new-sample", self._on_sample)
        bus = pipeline.get_bus()
        self._bus_watch = bus.add_watch(GLib.PRIORITY_DEFAULT, self._on_bus_message)

        self._valve, self._sink, self._feed = valve, sink, feed

    # ----- streaming-thread callbacks -------------------------------------

    def _on_source_buffer(self, pad: Gst.Pad, _info) -> Gst.PadProbeReturn:
        self.stats.source_frames += 1
        if self.stats.source_frames == 1:
            caps = pad.get_current_caps()
            if caps is not None:
                structure = caps.get_structure(0)
                self.width = structure.get_value("width")
                self.height = structure.get_value("height")
                log.info("capture caps: %s", caps.to_string())
        return Gst.PadProbeReturn.OK

    def _on_capture(self, capture: Gst.Element) -> Gst.FlowReturn:
        sample = capture.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        buffer = sample.get_buffer()
        with self._feed_lock:
            feed = self._feed
            if feed is None:
                return Gst.FlowReturn.FLUSHING
            caps = sample.get_caps()
            if self._feed_caps is None or not caps.is_equal(self._feed_caps):
                feed.set_property("caps", self._with_nominal_rate(caps))
                self._feed_caps = caps
            self._last_raw = buffer
            self._push_feed_locked(buffer)
            self._refresh_left = self.settings.refresh_count
        return Gst.FlowReturn.OK

    def _with_nominal_rate(self, caps: Gst.Caps) -> Gst.Caps:
        # Mutter advertises a variable frame rate (0/1); encoders need a nominal
        # rate for rate control and VBV sizing.
        text = re.sub(r",\s*(max-)?framerate=\(fraction\)[0-9]+/[0-9]+", "", caps.to_string())
        return Gst.Caps.from_string(f"{text}, framerate=(fraction){self.settings.fps}/1")

    def _push_feed_locked(self, buffer: Gst.Buffer) -> None:
        # A shallow copy shares the converted frame's memory; appsrc stamps its PTS.
        self._feed.emit("push-buffer", buffer.copy())
        self._last_feed_ns = time.monotonic_ns()

    def _refresh_loop(self) -> None:
        interval_ns = self.settings.refresh_ms * 1_000_000
        unlimited = self.settings.refresh_count == 0
        while not self._refresh_stop.wait(self.settings.refresh_ms / 1000):
            if self._consumer is None:
                continue
            with self._feed_lock:
                if self._last_raw is None or self._feed is None:
                    continue
                if not unlimited and self._refresh_left <= 0:
                    continue
                if time.monotonic_ns() - self._last_feed_ns < interval_ns:
                    continue
                self._push_feed_locked(self._last_raw)
                if not unlimited:
                    self._refresh_left -= 1
                self.stats.refresh_frames += 1

    def _on_encoder_input(self, _pad, info) -> Gst.PadProbeReturn:
        self._enqueue_times.append(time.monotonic_ns())
        return Gst.PadProbeReturn.OK

    def _on_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        buffer = sample.get_buffer()
        try:
            started = self._enqueue_times.popleft()
        except IndexError:
            started = None
        if started is not None:
            self.stats.record_encode_latency((time.monotonic_ns() - started) / 1e6)
        ok, mapping = buffer.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            data = bytes(mapping.data)
        finally:
            buffer.unmap(mapping)
        if not data:
            return Gst.FlowReturn.OK
        data, idr = self._parameter_sets.process(data)
        # key-int-max counts frames, but capture is damage-driven: on a quiet desktop a
        # frame-based interval can stretch to seconds, freezing the client that long after
        # any loss. Enforce the interval in wall-clock time as well.
        now_ns = time.monotonic_ns()
        if idr:
            self._last_idr_ns = now_ns
        elif now_ns - self._last_idr_ns >= self.idr_interval_ms * 1_000_000:
            self.request_keyframe()
        frame = EncodedFrame(self._next_frame_id, _monotonic_us(), data, idr)
        self._next_frame_id += 1
        self.stats.record_encoded(len(data), idr)
        self._first_frame.set()
        with self._lock:
            consumer = self._consumer
        if consumer is not None:
            consumer(frame)
        return Gst.FlowReturn.OK

    # ----- main-loop callbacks --------------------------------------------

    def _on_bus_message(self, _bus, message: Gst.Message) -> bool:
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            self._fail(f"{self.encoder}: {error.message} ({debug})")
        elif message.type == Gst.MessageType.WARNING:
            warning, _ = message.parse_warning()
            log.warning("gstreamer: %s", warning.message)
        elif message.type == Gst.MessageType.EOS:
            self._fail("capture stream ended")
        return True

    def _cursor_stream_closed(self) -> None:
        # Runs on the GLib main loop; reopening waits for D-Bus signals, so it
        # must not block that loop.
        threading.Thread(target=self._reopen_cursor_stream, name="cursor-reopen",
                         daemon=True).start()

    def _reopen_cursor_stream(self) -> None:
        if self._pipeline is None or self.failed:
            return
        # Idle refresh keeps re-feeding the last frame while the branch is swapped.
        self._remove_branch(self._capture)
        self._capture = []
        node_id = self._monitor.start_cursor_stream()
        if self._pipeline is None:
            return
        if node_id is None:
            self._fail("cursor stream could not be reopened")
            return
        try:
            self._capture = self._add_branch(self._capture_branch(node_id), sync=True)
        except PipelineError as error:
            self._fail(str(error))

    def _monitor_closed(self) -> None:
        self._fail("virtual monitor was closed by GNOME")

    def _fail(self, reason: str) -> None:
        if self.failed is None:
            self.failed = reason
            log.error("pipeline failed: %s", reason)
            self._first_frame.set()
            self._on_failure(reason)


class PipelineStats:
    """Counters written by streaming threads; read approximately by the logger."""

    def __init__(self) -> None:
        self.source_frames = 0
        self.refresh_frames = 0
        self.encoded_frames = 0
        self.encoded_bytes = 0
        self.keyframes = 0
        self._latency_sum_ms = 0.0
        self._latency_count = 0
        self._latency_max_ms = 0.0

    def record_encoded(self, size: int, idr: bool) -> None:
        self.encoded_frames += 1
        self.encoded_bytes += size
        self.keyframes += int(idr)

    def record_encode_latency(self, latency_ms: float) -> None:
        self._latency_sum_ms += latency_ms
        self._latency_count += 1
        self._latency_max_ms = max(self._latency_max_ms, latency_ms)

    def take_latency(self) -> tuple[float, float]:
        count = self._latency_count
        average = self._latency_sum_ms / count if count else 0.0
        peak = self._latency_max_ms
        self._latency_sum_ms, self._latency_count, self._latency_max_ms = 0.0, 0, 0.0
        return average, peak
