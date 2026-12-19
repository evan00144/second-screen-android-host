"""TCP host: handshake, display management, and per-client streaming."""

from __future__ import annotations

import collections
import logging
import select
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from . import protocol
from .pipeline import (ENCODER_ORDER, DisplayPipeline, EncodedFrame, EncodeSettings,
                       PipelineError, available_encoders)
from .mutter import MutterUnavailable

log = logging.getLogger(__name__)

HANDSHAKE_TIMEOUT_S = 5.0
SEND_TIMEOUT_S = 2.0
# Must hold a whole keyframe: with a smaller buffer every IDR (~100+ KB) blocks sendall
# for one or two ~40 ms adb round trips, which showed up as periodic stutter. Still small
# enough that a slow link backs up into FrameQueue, which drops cleanly to the next IDR.
SEND_BUFFER_BYTES = 256 * 1024
HEARTBEAT_INTERVAL_S = 1.0
STATS_INTERVAL_S = 5.0
FRAME_QUEUE_DEPTH = 3


@dataclass(frozen=True)
class HostConfig:
    port: int = 5000
    width: Optional[int] = None
    height: Optional[int] = None
    max_width: int = 1920
    max_height: int = 1200
    fps: int = 60
    bitrate: int = 8_000_000
    encoder: str = "auto"
    idr_interval_ms: int = 250
    refresh_ms: int = 33
    linger_s: float = 10.0
    cursor_mode: str = "embedded"


def fit_display_size(client_width: int, client_height: int,
                     max_width: int, max_height: int) -> tuple[int, int]:
    """Largest even size with the client's aspect ratio that fits the limits."""
    width, height = max(client_width, client_height), min(client_width, client_height)
    scale = min(1.0, max_width / width, max_height / height)
    fitted_width = max(320, int(width * scale) // 2 * 2)
    fitted_height = max(240, int(height * scale) // 2 * 2)
    return fitted_width, fitted_height


class FrameQueue:
    """Small latest-frames queue that never hands out a frame with missing references.

    When it must drop, it drops until the next IDR and asks the encoder for one,
    so the client only ever sees clean frame-ID gaps followed by an IDR.
    """

    def __init__(self, depth: int, request_keyframe) -> None:
        self._frames: collections.deque[EncodedFrame] = collections.deque()
        self._depth = depth
        self._request_keyframe = request_keyframe
        self._cond = threading.Condition()
        self._need_idr = True
        self._closed = False
        self.dropped = 0

    def push(self, frame: EncodedFrame) -> None:
        request = False
        with self._cond:
            if self._closed:
                return
            if frame.idr:
                self._need_idr = False
                if len(self._frames) >= self._depth:
                    self.dropped += len(self._frames)
                    self._frames.clear()
            elif self._need_idr:
                self.dropped += 1
                request = True
                frame = None
            elif len(self._frames) >= self._depth:
                self.dropped += 1
                self._need_idr = True
                request = True
                frame = None
            if frame is not None:
                self._frames.append(frame)
                self._cond.notify()
        if request:
            self._request_keyframe()

    def pop(self, timeout_s: float) -> Optional[EncodedFrame]:
        with self._cond:
            if not self._frames and not self._closed:
                self._cond.wait(timeout_s)
            return self._frames.popleft() if self._frames else None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._frames.clear()
            self._cond.notify_all()


class DisplayManager:
    """Owns the virtual monitor; reuses it across reconnects and lingers after disconnect."""

    def __init__(self, config: HostConfig, on_monitor_ready: Optional[Callable[[str], None]] = None,
                 on_monitor_removed: Optional[Callable[[], None]] = None) -> None:
        self._config = config
        self._on_monitor_ready = on_monitor_ready
        self._on_monitor_removed = on_monitor_removed
        self._lock = threading.RLock()
        self._display: Optional[DisplayPipeline] = None
        self._linger_timer: Optional[threading.Timer] = None
        self._broken_encoders: set[str] = set()
        installed = available_encoders()
        if config.encoder == "auto":
            self._encoders = [name for name in ENCODER_ORDER if name in installed]
        else:
            self._encoders = [config.encoder] if config.encoder in installed else []
        if not self._encoders:
            raise PipelineError(
                f"no usable H.264 encoder (requested {config.encoder}, installed {installed or 'none'}); "
                "install gstreamer1.0-plugins-bad (VA-API) or gstreamer1.0-plugins-ugly (x264)")
        log.info("encoder preference: %s", ", ".join(self._encoders))

    def acquire(self, width: int, height: int) -> DisplayPipeline:
        with self._lock:
            self._cancel_linger()
            display = self._display
            if display is not None and display.alive and (display.settings.width, display.settings.height) == (width, height):
                return display
            self._teardown_locked()
            last_error: Optional[Exception] = None
            for encoder in self._encoders:
                if encoder in self._broken_encoders:
                    continue
                settings = EncodeSettings(
                    width=width, height=height, fps=self._config.fps, bitrate=self._config.bitrate,
                    idr_interval_ms=self._config.idr_interval_ms, refresh_ms=self._config.refresh_ms,
                    cursor_mode=self._config.cursor_mode)
                candidate = DisplayPipeline(settings, encoder, on_failure=self._on_pipeline_failure,
                                            on_monitor_ready=self._on_monitor_ready)
                try:
                    candidate.start()
                except MutterUnavailable:
                    raise
                except Exception as error:  # noqa: BLE001 - try the next encoder
                    log.warning("encoder %s unavailable, trying the next one: %s", encoder, error)
                    self._broken_encoders.add(encoder)
                    last_error = error
                    continue
                self._display = candidate
                return candidate
            raise PipelineError(f"could not start any encoder: {last_error}")

    def release(self, display: DisplayPipeline) -> None:
        with self._lock:
            if display is not self._display:
                return
            if not display.alive:
                self._teardown_locked()
                return
            self._cancel_linger()
            timer = threading.Timer(self._config.linger_s, self._linger_expired, args=(display,))
            timer.daemon = True
            self._linger_timer = timer
            timer.start()

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_linger()
            self._teardown_locked()

    def _linger_expired(self, display: DisplayPipeline) -> None:
        with self._lock:
            if self._display is display and self._linger_timer is not None:
                log.info("no client for %.0fs; removing virtual monitor", self._config.linger_s)
                self._linger_timer = None
                self._teardown_locked()

    @staticmethod
    def _on_pipeline_failure(reason: str) -> None:
        # Called from GStreamer/GLib threads. Teardown must not happen here (a
        # streaming thread cannot set its own pipeline to NULL); the client
        # thread notices display.alive == False and releases the display.
        log.debug("display failure reported: %s", reason)

    def _cancel_linger(self) -> None:
        if self._linger_timer is not None:
            self._linger_timer.cancel()
            self._linger_timer = None

    def _teardown_locked(self) -> None:
        display, self._display = self._display, None
        if display is not None:
            if self._on_monitor_removed is not None:
                self._on_monitor_removed()
            display.stop()


class ClientSession:
    def __init__(self, sock: socket.socket, address, manager: DisplayManager, config: HostConfig,
                 on_state: Callable[["ClientSession", str, str], None]) -> None:
        self._sock = sock
        self._on_state = on_state
        self._address = address
        self._manager = manager
        self._config = config
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"client-{address[1]}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _run(self) -> None:
        try:
            self._serve()
        except (OSError, protocol.HandshakeError, PipelineError, MutterUnavailable) as error:
            if not self._stop.is_set():
                log.warning("client %s: %s", self._address, error)
        except Exception:  # noqa: BLE001 - never let one client kill the host
            log.exception("client %s crashed", self._address)
        finally:
            self._sock.close()
            log.info("client %s disconnected", self._address)
            self._on_state(self, "disconnected", "")

    def _serve(self) -> None:
        sock = self._sock
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER_BYTES)
        sock.settimeout(HANDSHAKE_TIMEOUT_S)
        hello = protocol.parse_client_hello(self._read_line())

        if self._config.width and self._config.height:
            width, height = self._config.width, self._config.height
        else:
            width, height = fit_display_size(hello.width, hello.height,
                                             self._config.max_width, self._config.max_height)
        log.info("client %s: %s (%dx%d) -> virtual monitor %dx%d",
                 self._address, hello.device, hello.width, hello.height, width, height)
        self._on_state(self, "connecting", hello.device)
        display = self._manager.acquire(width, height)
        try:
            sock.settimeout(SEND_TIMEOUT_S)
            sock.sendall(protocol.server_hello(display.width, display.height,
                                               self._config.fps, self._config.bitrate))
            self._on_state(self, "streaming", hello.device)
            self._stream(display)
        finally:
            self._manager.release(display)

    def _read_line(self) -> bytes:
        data = bytearray()
        while len(data) <= protocol.MAX_HANDSHAKE_BYTES:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise OSError("client closed before sending handshake")
            newline = chunk.find(b"\n")
            if newline >= 0:
                data += chunk[:newline]
                return bytes(data)
            data += chunk
        raise protocol.HandshakeError("handshake exceeds 64 KiB or has no newline")

    def _stream(self, display: DisplayPipeline) -> None:
        queue = FrameQueue(FRAME_QUEUE_DEPTH, display.request_keyframe)
        display.attach(queue.push)
        sock = self._sock
        heartbeat = protocol.heartbeat_packet()
        last_send = time.monotonic()
        stats = _SessionStats(display)
        try:
            while not self._stop.is_set():
                if not display.alive:
                    raise PipelineError(display.failed or "display stopped")
                frame = queue.pop(timeout_s=0.25)
                now = time.monotonic()
                if frame is not None:
                    sock.sendall(protocol.video_header(frame.frame_id, frame.timestamp_us, len(frame.data))
                                 + frame.data)
                    stats.sent(len(frame.data), time.monotonic() - now)
                    last_send = now
                elif now - last_send >= HEARTBEAT_INTERVAL_S:
                    sock.sendall(heartbeat)
                    last_send = now
                if _peer_closed(sock):
                    return
                stats.maybe_log(queue.dropped)
        finally:
            display.detach(queue.push)
            queue.close()


def _peer_closed(sock: socket.socket) -> bool:
    """The Android client never sends after the handshake; readable means EOF or garbage."""
    readable, _, _ = select.select([sock], [], [], 0)
    if not readable:
        return False
    try:
        return sock.recv(4096, socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False


class _SessionStats:
    def __init__(self, display: DisplayPipeline) -> None:
        self._display = display
        self._next_log = time.monotonic() + STATS_INTERVAL_S
        self._window_start = time.monotonic()
        self._sent_frames = 0
        self._sent_bytes = 0
        self._send_max_ms = 0.0
        self._last_source = display.stats.source_frames
        self._last_refresh = display.stats.refresh_frames
        self._last_encoded = display.stats.encoded_frames
        self._last_dropped = 0

    def sent(self, size: int, duration_s: float) -> None:
        self._sent_frames += 1
        self._sent_bytes += size
        self._send_max_ms = max(self._send_max_ms, duration_s * 1000)

    def maybe_log(self, dropped: int) -> None:
        now = time.monotonic()
        if now < self._next_log:
            return
        elapsed = max(1e-3, now - self._window_start)
        pipeline_stats = self._display.stats
        source = pipeline_stats.source_frames - self._last_source
        refresh = pipeline_stats.refresh_frames - self._last_refresh
        encoded = pipeline_stats.encoded_frames - self._last_encoded
        latency_avg, latency_max = pipeline_stats.take_latency()
        log.info("stats %s %dx%d: source %.1f fps (+%.1f refresh), encoded %.1f fps, sent %.1f fps, %.2f Mbps, "
                 "encode %.1f/%.1f ms avg/max, send max %.1f ms, drop +%d",
                 self._display.encoder, self._display.width, self._display.height,
                 source / elapsed, refresh / elapsed, encoded / elapsed, self._sent_frames / elapsed,
                 self._sent_bytes * 8 / elapsed / 1e6, latency_avg, latency_max,
                 self._send_max_ms, dropped - self._last_dropped)
        self._last_source = pipeline_stats.source_frames
        self._last_refresh = pipeline_stats.refresh_frames
        self._last_encoded = pipeline_stats.encoded_frames
        self._last_dropped = dropped
        self._sent_frames = self._sent_bytes = 0
        self._send_max_ms = 0.0
        self._window_start = now
        self._next_log = now + STATS_INTERVAL_S


class Host:
    """Accepts tablet connections on 127.0.0.1:<port> (reached through adb reverse).

    `on_client(state, device)` reports the active client: "connecting" (handshake
    received, monitor being created), "streaming", or "disconnected".
    """

    def __init__(self, config: HostConfig, on_client: Optional[Callable[[str, str], None]] = None,
                 on_monitor_ready: Optional[Callable[[str], None]] = None,
                 on_monitor_removed: Optional[Callable[[], None]] = None) -> None:
        self._config = config
        self._on_client = on_client
        self._manager = DisplayManager(config, on_monitor_ready, on_monitor_removed)
        self._lock = threading.Lock()
        self._active: Optional[ClientSession] = None
        self._listener: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stopping = threading.Event()

    @property
    def running(self) -> bool:
        return self._thread is not None

    def start(self) -> None:
        """Bind the port and accept in the background; raises OSError if the port is taken."""
        if self._thread is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", self._config.port))
            listener.listen(4)
        except OSError:
            listener.close()
            raise
        listener.settimeout(0.5)
        self._listener = listener
        self._stopping.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="accept", daemon=True)
        self._thread.start()
        log.info("listening on 127.0.0.1:%d", self._config.port)

    def stop(self) -> None:
        """Stop accepting, disconnect the client and remove the virtual monitor."""
        self._stopping.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=3.0)
        self.drop_now()

    def drop_now(self) -> None:
        """Disconnect the client and remove the virtual monitor without lingering
        (the tablet is unplugged, so it is not coming back within the linger time)."""
        with self._lock:
            active, self._active = self._active, None
        if active is not None:
            active.stop()
            active.thread.join(timeout=3.0)
        self._manager.shutdown()
        if active is not None and self._on_client is not None:
            self._on_client("disconnected", "")

    def serve_forever(self) -> None:
        self.start()
        try:
            while not self._stopping.wait(1.0):
                pass
        finally:
            self.stop()

    def _accept_loop(self) -> None:
        listener = self._listener
        try:
            while not self._stopping.is_set():
                try:
                    sock, address = listener.accept()
                except socket.timeout:
                    continue
                except OSError as error:
                    log.error("accept failed: %s", error)
                    break
                log.info("client %s connected", address)
                # The newest connection wins: Android reconnects replace half-dead sockets.
                session = ClientSession(sock, address, self._manager, self._config, self._session_state)
                with self._lock:
                    previous, self._active = self._active, session
                if previous is not None:
                    previous.stop()
                    previous.thread.join(timeout=3.0)
                session.start()
        finally:
            listener.close()

    def _session_state(self, session: ClientSession, state: str, device: str) -> None:
        with self._lock:
            if session is not self._active:
                return  # replaced or dropped; its successor reports for itself
            if state == "disconnected":
                self._active = None
        if self._on_client is not None:
            self._on_client(state, device)
