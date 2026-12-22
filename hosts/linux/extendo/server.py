"""TCP host: handshake, display management, and per-client streaming."""

from __future__ import annotations

import collections
import fcntl
import logging
import os
import selectors
import socket
import ssl
import struct
import termios
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from . import protocol
from .pipeline import (ENCODER_ORDER, DisplayPipeline, EncodedFrame, EncodeSettings,
                       PipelineError, available_encoders)
from .mutter import MutterUnavailable
from .pairing import PIN_LIFETIME_S, PairingError, PairingManager
from .tls import TlsIdentity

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
# With `keyframe-request` the client asks for a keyframe whenever it loses one, so
# periodic keyframes are only a safety net.
SAFETY_IDR_INTERVAL_MS = 10_000
LOOP_TIMEOUT_S = 0.25
MAX_READ_PER_WAKE = 64 * 1024
INPUT_RETRY_S = 2.0
MAX_INPUT_RETRY_S = 30.0


@dataclass(frozen=True)
class HostConfig:
    port: int = 5000
    width: Optional[int] = None
    height: Optional[int] = None
    max_width: int = 1920
    max_height: int = 1200
    fps: int = 60
    capture_fps: int = 0
    bitrate: int = 8_000_000
    encoder: str = "auto"
    # auto: the client's preference (it lists h265 only with a hardware decoder);
    # h265: HEVC whenever the client takes it; h264: never HEVC.
    codec: str = "auto"
    idr_interval_ms: int = 250
    refresh_ms: int = 33
    linger_s: float = 10.0
    cursor_mode: str = "embedded"
    lan_port: int = 5001
    # Over Wi-Fi keyframes come less often: each is ~100+ KB of airtime, TCP does not
    # lose data, and host-side drops request a keyframe at once anyway.
    lan_idr_interval_ms: int = 1000
    min_bitrate: int = 1_500_000
    # Idle refresh: re-feed the last frame this many times after a change (0 = forever).
    refresh_count: int = 3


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
        # Readable while frames are waiting (or wake() was called): lets the session
        # loop wait for frames and client packets in one select().
        self._wake_fd = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)

    def fileno(self) -> int:
        return self._wake_fd

    def wake(self) -> None:
        with self._cond:
            if not self._closed:
                os.eventfd_write(self._wake_fd, 1)

    def clear_wake(self) -> None:
        with self._cond:
            if self._closed:
                return
            try:
                os.eventfd_read(self._wake_fd)
            except BlockingIOError:
                pass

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
                os.eventfd_write(self._wake_fd, 1)
        if request:
            self._request_keyframe()

    def pop(self, timeout_s: float) -> Optional[EncodedFrame]:
        with self._cond:
            if not self._frames and not self._closed:
                self._cond.wait(timeout_s)
            return self._frames.popleft() if self._frames else None

    def pop_nowait(self) -> Optional[EncodedFrame]:
        with self._cond:
            return self._frames.popleft() if self._frames else None

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._frames.clear()
            self._cond.notify_all()
            os.close(self._wake_fd)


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
        self._broken_encoders: set[tuple[str, str]] = set()
        self._encoders: dict[str, list[str]] = {}
        for codec in protocol.CODECS:
            installed = available_encoders(codec)
            if config.encoder == "auto":
                self._encoders[codec] = [name for name in ENCODER_ORDER if name in installed]
            else:
                self._encoders[codec] = [config.encoder] if config.encoder in installed else []
            if codec == "h264" and not self._encoders[codec]:
                raise PipelineError(
                    f"no usable H.264 encoder (requested {config.encoder}, installed {installed or 'none'}); "
                    "install gstreamer1.0-plugins-bad (VA-API) or gstreamer1.0-plugins-ugly (x264)")
        if config.codec == "h264":
            self._encoders["h265"] = []
        log.info("encoder preference: %s", "; ".join(
            f"{codec}: {', '.join(names)}" for codec, names in self._encoders.items() if names))

    def codecs_for(self, decoders: tuple[str, ...]) -> list[str]:
        """Codecs to try for a client, best first; always ends with h264."""
        if self._config.codec == "h265":
            wanted = [codec for codec in ("h265", "h264") if codec in decoders]
        elif self._config.codec == "h264":
            wanted = []
        else:
            wanted = list(decoders)
        ordered = [codec for codec in wanted if self._usable(codec)]
        if "h264" not in ordered:
            ordered.append("h264")
        return ordered

    def _usable(self, codec: str) -> bool:
        return any((codec, name) not in self._broken_encoders for name in self._encoders.get(codec, ()))

    def acquire(self, width: int, height: int, codecs: tuple[str, ...] | list[str] = ("h264",)) -> DisplayPipeline:
        with self._lock:
            self._cancel_linger()
            display = self._display
            viable = [codec for codec in codecs if self._usable(codec)] or ["h264"]
            if (display is not None and display.alive and display.codec == viable[0]
                    and (display.settings.width, display.settings.height) == (width, height)):
                return display
            self._teardown_locked()
            last_error: Optional[Exception] = None
            candidates = [(codec, encoder) for codec in viable for encoder in self._encoders.get(codec, ())]
            for codec, encoder in candidates:
                if (codec, encoder) in self._broken_encoders:
                    continue
                settings = EncodeSettings(
                    width=width, height=height, fps=self._config.fps,
                    capture_fps=self._config.capture_fps, bitrate=self._config.bitrate,
                    # The wall-clock interval per client (DisplayPipeline.idr_interval_ms)
                    # is what usually forces keyframes; key-int-max only caps the gap.
                    idr_interval_ms=SAFETY_IDR_INTERVAL_MS,
                    refresh_ms=self._config.refresh_ms,
                    refresh_count=self._config.refresh_count,
                    cursor_mode=self._config.cursor_mode,
                    codec=codec)
                candidate = DisplayPipeline(settings, encoder, on_failure=self._on_pipeline_failure,
                                            on_monitor_ready=self._on_monitor_ready)
                try:
                    candidate.start()
                except MutterUnavailable:
                    raise
                except Exception as error:  # noqa: BLE001 - try the next encoder
                    log.warning("%s encoder %s unavailable, trying the next one: %s", codec, encoder, error)
                    self._broken_encoders.add((codec, encoder))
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


USB = "usb"
WIFI = "wifi"

# Features this host always accepts; input ones depend on InputControl.
BASE_FEATURES = frozenset({protocol.FEATURE_REPORT, protocol.FEATURE_KEYFRAME_REQUEST})
INPUT_FEATURES = frozenset({protocol.FEATURE_INPUT, protocol.FEATURE_INPUT_STATE})


class InputControl:
    """Host-wide input state: the user's switch, the screen lock, and how to make an
    injector for a display (`factory(display)`, see remote_input.InputInjector)."""

    def __init__(self, factory: Callable[[DisplayPipeline], object], enabled: bool = True) -> None:
        self.factory = factory
        self.enabled = enabled
        self.locked = False
        # What the streaming client gets right now: "on", "off", "locked",
        # "unavailable", or "" when no client streams with input.
        self.state = ""
        self.on_state: Optional[Callable[[str], None]] = None

    def publish(self, state: str) -> None:
        if state != self.state:
            self.state = state
            if self.on_state is not None:
                self.on_state(state)


class ClientSession:
    """One connection: handshake (and, on Wi-Fi, TLS + token check or pairing), then streaming.

    A session becomes the host's active client only after a valid hello, so a
    pairing connection or a stray probe never interrupts the current stream.
    """

    def __init__(self, sock: socket.socket, address, manager: DisplayManager, config: HostConfig,
                 on_state: Callable[["ClientSession", str, str], None],
                 claim: Callable[["ClientSession"], bool], transport: str = USB,
                 tls: Optional[TlsIdentity] = None, pairing: Optional[PairingManager] = None,
                 on_done: Optional[Callable[["ClientSession"], None]] = None,
                 input_control: Optional[InputControl] = None) -> None:
        self._sock = sock
        self._raw = sock
        self._on_state = on_state
        self._claim = claim
        self._on_done = on_done
        self._address = address
        self._manager = manager
        self._config = config
        self._tls = tls
        self._pairing = pairing
        self._buffer = bytearray()
        self._stop = threading.Event()
        self._input_control = input_control
        self._queue: Optional[FrameQueue] = None
        self.features: frozenset = frozenset()
        self.transport = transport
        self.device = ""
        self.thread = threading.Thread(target=self._run, name=f"{transport}-client-{address[1]}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            # Plain socket shutdown, also for TLS: SSLSocket.shutdown would tear down the
            # SSL object under the streaming thread.
            socket.socket.shutdown(self._raw, socket.SHUT_RDWR)
        except OSError:
            pass

    def wake(self) -> None:
        """Make the streaming loop re-check host state (input switch, screen lock)."""
        queue = self._queue
        if queue is not None:
            queue.wake()

    def _run(self) -> None:
        try:
            self._serve()
        except (OSError, protocol.HandshakeError, protocol.ProtocolError, PipelineError,
                MutterUnavailable) as error:
            if not self._stop.is_set():
                log.warning("client %s (%s): %s", self._address, self.transport, error)
        except Exception:  # noqa: BLE001 - never let one client kill the host
            log.exception("client %s crashed", self._address)
        finally:
            self._sock.close()
            log.info("client %s (%s) disconnected", self._address, self.transport)
            self._on_state(self, "disconnected", "")
            if self._on_done is not None:
                self._on_done(self)

    def _serve(self) -> None:
        sock = self._sock
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER_BYTES)
        sock.settimeout(HANDSHAKE_TIMEOUT_S)
        if self.transport == WIFI:
            _set_video_priority(sock)
            tls_sock = self._tls.server_context().wrap_socket(
                sock, server_side=True, do_handshake_on_connect=False)
            # wrap_socket() detaches `sock`; stop() must now shut down the TLS socket's fd.
            self._sock = self._raw = sock = tls_sock
            if self._stop.is_set():
                raise OSError("host stopping")
            sock.do_handshake()
        message = protocol.parse_message(self._read_line())
        if "pair" in message:
            if self.transport != WIFI or self._pairing is None:
                raise protocol.HandshakeError("pairing is only offered on the Wi-Fi port")
            self._pair(message)
            return
        hello = protocol.client_hello_from(message)
        if self.transport == WIFI:
            if self._pairing is None or self._pairing.verify_token(message.get("token")) is None:
                log.warning("client %s: %s is not paired (or was forgotten)", self._address, hello.device)
                sock.sendall(protocol.error_reply(
                    "unpaired", "This device is not paired with the computer. Pair it again."))
                return
        self.device = hello.device

        if self._config.width and self._config.height:
            width, height = self._config.width, self._config.height
        else:
            width, height = fit_display_size(hello.width, hello.height,
                                             self._config.max_width, self._config.max_height)
        host_features = BASE_FEATURES | (INPUT_FEATURES if self._input_control is not None else frozenset())
        self.features = hello.features & host_features
        if not self._claim(self):
            return
        log.info("client %s (%s): %s (%dx%d) -> virtual monitor %dx%d, features: %s",
                 self._address, self.transport, hello.device, hello.width, hello.height, width, height,
                 ", ".join(sorted(self.features)) or "none")
        self._on_state(self, "connecting", hello.device)
        try:
            if self._input_control is not None and self._input_control.locked:
                # gnome-shell refuses new screen-sharing sessions while locked.
                raise MutterUnavailable("The computer is locked. Unlock it to show the display.",
                                        transient=True)
            display = self._manager.acquire(width, height, codecs=self._manager.codecs_for(hello.decoders))
        except MutterUnavailable as error:
            if error.transient:
                sock.sendall(protocol.error_reply("display", str(error)))
            raise
        try:
            sock.settimeout(SEND_TIMEOUT_S)
            sock.sendall(protocol.server_hello(display.width, display.height,
                                               self._config.fps, self._config.bitrate,
                                               codec=getattr(display, "codec", "h264"),
                                               features=self.features))
            self._on_state(self, "streaming", hello.device)
            self._stream(display)
        finally:
            self._manager.release(display)

    # ----- pairing (Wi-Fi only) ---------------------------------------------

    def _pair(self, message: dict) -> None:
        sock, pairing = self._sock, self._pairing
        device = message.get("device")
        device = device[:128] if isinstance(device, str) and device.strip() else "Android device"
        try:
            if message.get("pair") != "start":
                raise PairingError("unexpected pairing message")
            pairing.begin(device)
            sock.sendall(protocol.json_line({"pair": "pin"}))
            # The user is typing the code on the device.
            sock.settimeout(PIN_LIFETIME_S + 5)
            step = protocol.parse_message(self._read_line())
            if step.get("pair") != "pake":
                raise PairingError("unexpected pairing message")
            exchange = pairing.exchange(self._tls.fingerprint, step.get("x"))
            sock.settimeout(HANDSHAKE_TIMEOUT_S * 6)
            sock.sendall(protocol.json_line({"pair": "pake", "y": exchange.y_hex,
                                             "confirm": exchange.server_confirm.hex()}))
            step = protocol.parse_message(self._read_line())
            if step.get("pair") != "confirm":
                raise PairingError("unexpected pairing message")
            token = pairing.finish(exchange, step.get("confirm"), device)
        except PairingError as error:
            log.warning("pairing with %s (%s) failed: %s", device, self._address, error)
            sock.sendall(protocol.error_reply("pairing", str(error)))
            return
        sock.sendall(protocol.json_line({"pair": "ok", "token": token, "host": socket.gethostname(),
                                         "id": self._tls.fingerprint_hex}))

    def _read_line(self) -> bytes:
        data = self._buffer
        while True:
            newline = data.find(b"\n")
            if newline >= 0:
                line = bytes(data[:newline])
                del data[:newline + 1]
                return line
            if len(data) > protocol.MAX_HANDSHAKE_BYTES:
                raise protocol.HandshakeError("handshake exceeds 64 KiB or has no newline")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise OSError("client closed before sending handshake")
            data += chunk

    # ----- streaming --------------------------------------------------------

    def _stream(self, display: DisplayPipeline) -> None:
        wifi = self.transport == WIFI
        features = self.features
        if protocol.FEATURE_KEYFRAME_REQUEST in features:
            display.idr_interval_ms = SAFETY_IDR_INTERVAL_MS
        else:
            display.idr_interval_ms = self._config.lan_idr_interval_ms if wifi else self._config.idr_interval_ms
        display.set_bitrate(self._config.bitrate)
        rate = _RateController(display, self._config.bitrate, self._config.min_bitrate,
                               self._config.fps) if wifi else None
        stats = _SessionStats(display, self.transport)
        loop = _StreamLoop(self, display, rate, stats)
        self._queue = loop.queue
        try:
            loop.run()
        finally:
            self._queue = None
            loop.close()

    def _receive(self) -> Optional[bytes]:
        """Everything the client has sent so far, without blocking; None on EOF."""
        sock = self._sock
        chunks: list[bytes] = []
        size = 0
        # Non-blocking for the read only (with a timeout, Python would wait for more
        # data). Same thread as the writes: one OpenSSL object must not be shared.
        sock.settimeout(0)
        try:
            while size < MAX_READ_PER_WAKE:
                data = sock.recv(16384)
                if not data:
                    return None
                chunks.append(data)
                size += len(data)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
            pass
        finally:
            sock.settimeout(SEND_TIMEOUT_S)
        return b"".join(chunks)


class _StreamLoop:
    """The streaming half of a session, single-threaded: waits on the frame queue and
    the client socket together, sends frames and heartbeats, and handles the client's
    control packets (input, keyframe requests, receiver reports)."""

    def __init__(self, session: ClientSession, display: DisplayPipeline,
                 rate: Optional["_RateController"], stats: "_SessionStats") -> None:
        self.session = session
        self.display = display
        self.rate = rate
        self.stats = stats
        self.features = session.features
        self.queue = FrameQueue(FRAME_QUEUE_DEPTH, display.request_keyframe)
        self.parser = protocol.ClientPacketParser()
        self.last_sent_id = 0
        control = session._input_control
        self.input_control = control if protocol.FEATURE_INPUT in self.features else None
        self.injector = None
        self._input_state: Optional[tuple[bool, bool]] = None
        self._next_input_retry = 0.0
        self._input_retry_s = INPUT_RETRY_S / 2

    def run(self) -> None:
        session, display, queue = self.session, self.display, self.queue
        sock = session._sock
        heartbeat = protocol.heartbeat_packet()
        if self.input_control is not None:
            try:
                self.injector = self.input_control.factory(display)
            except Exception as error:  # noqa: BLE001 - input is optional
                log.warning("touch input unavailable: %s", error)
        self._update_input(time.monotonic())
        display.attach(queue.push)
        selector = selectors.DefaultSelector()
        selector.register(sock.fileno(), selectors.EVENT_READ, "socket")
        selector.register(queue.fileno(), selectors.EVENT_READ, "frames")
        last_send = time.monotonic()
        try:
            while not session._stop.is_set():
                if not display.alive:
                    raise PipelineError(display.failed or "display stopped")
                readable = {key.data for key, _ in selector.select(LOOP_TIMEOUT_S)}
                if "frames" in readable:
                    queue.clear_wake()
                if "socket" in readable or (isinstance(sock, ssl.SSLSocket) and sock.pending()):
                    data = session._receive()
                    if data is None:
                        return
                    if data:
                        for message in self.parser.feed(data):
                            self._dispatch(message)
                while (frame := queue.pop_nowait()) is not None:
                    started = time.monotonic()
                    if self.rate is not None:
                        self.rate.before_send(sock)
                    sock.sendall(protocol.video_header(frame.frame_id, frame.timestamp_us, len(frame.data))
                                 + frame.data)
                    duration = time.monotonic() - started
                    self.last_sent_id = frame.frame_id
                    self.stats.sent(len(frame.data), duration)
                    if self.rate is not None:
                        self.rate.after_send(duration)
                    last_send = started
                now = time.monotonic()
                if now - last_send >= HEARTBEAT_INTERVAL_S:
                    sock.sendall(heartbeat)
                    last_send = now
                self._update_input(now)
                if self.rate is not None:
                    self.rate.update(now, queue.dropped)
                self.stats.maybe_log(queue.dropped)
        finally:
            selector.close()
            display.detach(queue.push)

    def close(self) -> None:
        self.queue.close()
        if self.injector is not None:
            self.injector.stop()
            self.injector = None
        if self.input_control is not None:
            self.input_control.publish("")

    # ----- client packets --------------------------------------------------

    def _dispatch(self, message) -> None:
        if isinstance(message, (protocol.Touch, protocol.Pointer)):
            if self.injector is None or not self._accepting():
                return
            if isinstance(message, protocol.Touch):
                self.injector.touch(message)
            else:
                self.injector.pointer(message)
        elif isinstance(message, protocol.KeyframeRequest):
            if protocol.FEATURE_KEYFRAME_REQUEST in self.features:
                self.display.request_keyframe()
        elif isinstance(message, protocol.ReceiverReport):
            if protocol.FEATURE_REPORT not in self.features:
                return
            in_flight = max(0, self.last_sent_id - message.last_rendered_id) if message.last_rendered_id else 0
            self.stats.report(message, in_flight)
            if self.rate is not None:
                self.rate.on_report(in_flight)

    # ----- input state -----------------------------------------------------

    def _accepting(self) -> bool:
        control = self.input_control
        return (control is not None and control.enabled and not control.locked
                and self.injector is not None and self.injector.ready)

    def _update_input(self, now: float) -> None:
        control, injector = self.input_control, self.injector
        if control is None:
            return
        if injector is not None and control.enabled and not control.locked and not injector.ready \
                and now >= self._next_input_retry:
            if injector.ensure():
                self._input_retry_s = INPUT_RETRY_S
            else:
                self._input_retry_s = min(MAX_INPUT_RETRY_S, self._input_retry_s * 2)
            self._next_input_retry = now + self._input_retry_s
        state = (self._accepting(), bool(control.locked))
        if state == self._input_state:
            return
        if not state[0] and injector is not None:
            injector.release_all()
        self._input_state = state
        label = ("on" if state[0] else "locked" if state[1] else
                 "off" if not control.enabled else "unavailable")
        log.info("touch input %s", label)
        control.publish(label)
        if protocol.FEATURE_INPUT_STATE in self.features:
            self.session._sock.sendall(protocol.input_state_packet(*state))


def _set_video_priority(sock: socket.socket) -> None:
    """DSCP CS5: Wi-Fi drivers map it to the WMM video access category."""
    for level, option in ((socket.IPPROTO_IP, socket.IP_TOS), (socket.IPPROTO_IPV6, socket.IPV6_TCLASS)):
        try:
            sock.setsockopt(level, option, 0xA0)
        except OSError:
            pass


def _unsent_bytes(sock: socket.socket) -> int:
    """Bytes in the kernel send queue (not yet acknowledged by the device)."""
    try:
        raw = fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0\0\0\0")
    except OSError:
        return 0
    return struct.unpack("i", raw)[0]


class _RateController:
    """Adaptive bitrate for Wi-Fi: back off when the link cannot drain what we send.

    Signals: bytes still queued in the kernel when the next frame is ready (the link
    is slower than the encoder), sendall blocking, FrameQueue drops, and, from clients
    that send receiver reports, frames sent but not yet rendered (in flight) staying
    high for two reports in a row. Backs off multiplicatively, then probes upwards
    slowly once everything stays calm. The first seconds are ignored: pipeline start-up
    and the first keyframe always look congested.
    """

    WINDOW_S = 0.25
    BACKLOG_FLOOR = 48 * 1024
    SLOW_SEND_S = 0.05
    DECREASE = 0.7
    INCREASE = 1.15
    DECREASE_HOLD_S = 0.5
    INCREASE_AFTER_S = 3.0
    STARTUP_GRACE_S = 2.0

    def __init__(self, display: DisplayPipeline, max_bitrate: int, min_bitrate: int,
                 fps: int = 60) -> None:
        self._display = display
        self._in_flight_limit = max(4, fps // 10)
        self._high_reports = 0
        self._report_congested = self._report_busy = False
        self._max = max_bitrate
        self._min = min(min_bitrate, max_bitrate)
        self._bitrate = max_bitrate
        now = time.monotonic()
        self._grace_until = self._window_end = now + self.STARTUP_GRACE_S
        self._last_decrease = 0.0
        self._calm_since = now
        self._samples = self._congested = 0
        self._last_dropped = 0

    def before_send(self, sock: socket.socket) -> None:
        backlog = _unsent_bytes(sock)
        self._samples += 1
        # About 100 ms of video at the current rate, never less than a small keyframe.
        if backlog > max(self.BACKLOG_FLOOR, self._bitrate // 80):
            self._congested += 1

    def after_send(self, duration_s: float) -> None:
        if duration_s > self.SLOW_SEND_S:
            self._congested += 1

    def on_report(self, in_flight: int) -> None:
        if in_flight > self._in_flight_limit:
            self._high_reports += 1
            self._report_busy = True
            if self._high_reports >= 2:
                self._report_congested = True
        else:
            self._high_reports = 0

    def update(self, now: float, dropped: int) -> None:
        if now < self._grace_until:
            self._last_dropped = dropped
            self._samples = self._congested = 0
            self._report_congested = self._report_busy = False
            return
        if now < self._window_end:
            return
        dropped_now, self._last_dropped = dropped - self._last_dropped, dropped
        congested = dropped_now > 0 or self._report_congested or (
            self._samples and self._congested * 2 >= self._samples)
        # One backlogged sample per window is just a keyframe going out; it must not
        # block recovery.
        busy = self._report_busy or self._congested * 4 > self._samples
        self._samples = self._congested = 0
        self._report_congested = self._report_busy = False
        self._window_end = now + self.WINDOW_S
        if congested:
            self._calm_since = now
            if now - self._last_decrease >= self.DECREASE_HOLD_S and self._bitrate > self._min:
                self._last_decrease = now
                self._set(max(self._min, int(self._bitrate * self.DECREASE)), "congested")
        elif busy:
            self._calm_since = now
        elif now - self._calm_since >= self.INCREASE_AFTER_S and self._bitrate < self._max:
            self._calm_since = now
            self._set(min(self._max, int(self._bitrate * self.INCREASE)), "link clear")

    @property
    def bitrate(self) -> int:
        return self._bitrate

    def _set(self, bitrate: int, reason: str) -> None:
        log.info("wifi bitrate %.1f -> %.1f Mbps (%s)", self._bitrate / 1e6, bitrate / 1e6, reason)
        self._bitrate = bitrate
        self._display.set_bitrate(bitrate)


class _SessionStats:
    def __init__(self, display: DisplayPipeline, transport: str = USB) -> None:
        self._display = display
        self._transport = transport
        self._next_log = time.monotonic() + STATS_INTERVAL_S
        self._window_start = time.monotonic()
        self._sent_frames = 0
        self._sent_bytes = 0
        self._send_max_ms = 0.0
        self._last_source = display.stats.source_frames
        self._last_refresh = display.stats.refresh_frames
        self._last_encoded = display.stats.encoded_frames
        self._last_dropped = 0
        self._reset_reports()

    def _reset_reports(self) -> None:
        self._reports = 0
        self._rx = self._rendered = self._client_dropped = 0
        self._in_flight_max = 0
        self._decode_p50_weighted = self._decode_frames = self._decode_max_us = 0

    def report(self, report: protocol.ReceiverReport, in_flight: int) -> None:
        self._reports += 1
        self._rx += report.received
        self._rendered += report.rendered
        self._client_dropped += report.dropped
        self._in_flight_max = max(self._in_flight_max, in_flight)
        # Idle reports carry no samples; weight each report's median by its frame count.
        frames = report.rendered + report.dropped
        if frames:
            self._decode_p50_weighted += report.decode_p50_us * frames
            self._decode_frames += frames
        self._decode_max_us = max(self._decode_max_us, report.decode_max_us)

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
        log.info("stats %s/%s %dx%d %.1f Mbps target: source %.1f fps (+%.1f refresh), encoded %.1f fps, sent %.1f fps, %.2f Mbps, "
                 "encode %.1f/%.1f ms avg/max, send max %.1f ms, drop +%d",
                 self._transport, self._display.encoder, self._display.width, self._display.height,
                 self._display.bitrate / 1e6, source / elapsed, refresh / elapsed, encoded / elapsed, self._sent_frames / elapsed,
                 self._sent_bytes * 8 / elapsed / 1e6, latency_avg, latency_max,
                 self._send_max_ms, dropped - self._last_dropped)
        if self._reports:
            log.info("stats %s client: rx %.1f fps, render %.1f fps, client drop +%d, in flight max %d, "
                     "decode %.1f/%.1f ms p50/max",
                     self._transport, self._rx / elapsed, self._rendered / elapsed, self._client_dropped,
                     self._in_flight_max, self._decode_p50_weighted / max(1, self._decode_frames) / 1000,
                     self._decode_max_us / 1000)
        self._reset_reports()
        self._last_source = pipeline_stats.source_frames
        self._last_refresh = pipeline_stats.refresh_frames
        self._last_encoded = pipeline_stats.encoded_frames
        self._last_dropped = dropped
        self._sent_frames = self._sent_bytes = 0
        self._send_max_ms = 0.0
        self._window_start = now
        self._next_log = now + STATS_INTERVAL_S


class Host:
    """Accepts tablet connections: USB on 127.0.0.1:<port> (through adb reverse) and,
    when enabled, Wi-Fi on [::]:<lan_port> (TLS, paired devices only).

    `on_client(state, device)` reports the active client: "connecting" (handshake
    received, monitor being created), "streaming", or "disconnected".
    """

    MAX_PENDING_WIFI = 8

    def __init__(self, config: HostConfig, on_client: Optional[Callable[[str, str], None]] = None,
                 on_monitor_ready: Optional[Callable[[str], None]] = None,
                 on_monitor_removed: Optional[Callable[[], None]] = None,
                 pairing: Optional[PairingManager] = None,
                 tls: Optional[TlsIdentity] = None,
                 input_control: Optional[InputControl] = None) -> None:
        self._config = config
        self.input_control = input_control
        self._on_client = on_client
        self._manager = DisplayManager(config, on_monitor_ready, on_monitor_removed)
        self._pairing = pairing
        self.tls = tls
        self._lock = threading.Lock()
        self._active: Optional[ClientSession] = None
        self._pending: set[ClientSession] = set()
        self._listeners: dict[str, tuple[socket.socket, threading.Thread, threading.Event]] = {}

    @property
    def running(self) -> bool:
        return USB in self._listeners

    @property
    def wifi_running(self) -> bool:
        return WIFI in self._listeners

    @property
    def active_transport(self) -> str:
        with self._lock:
            return self._active.transport if self._active is not None else ""

    def start(self) -> None:
        """Bind the USB port and accept in the background; raises OSError if the port is taken."""
        if USB in self._listeners:
            return
        listener = _bind(socket.AF_INET, "127.0.0.1", self._config.port)
        self._serve(USB, listener)
        log.info("listening on 127.0.0.1:%d (USB via adb reverse)", self._config.port)

    def start_wifi(self) -> None:
        """Bind the Wi-Fi port on every interface; raises OSError if it is taken."""
        if WIFI in self._listeners:
            return
        if self.tls is None or self._pairing is None:
            raise OSError("Wi-Fi needs a TLS identity and pairing")
        try:
            listener = _bind(socket.AF_INET6, "::", self._config.lan_port)
        except OSError:
            listener = _bind(socket.AF_INET, "0.0.0.0", self._config.lan_port)
        self._serve(WIFI, listener)
        log.info("listening on port %d (Wi-Fi, TLS)", self._config.lan_port)

    def set_touch(self, enabled: bool) -> None:
        if self.input_control is not None:
            self.input_control.enabled = enabled
            self._wake_active()

    def set_locked(self, locked: bool) -> None:
        if self.input_control is not None:
            self.input_control.locked = locked
            self._wake_active()

    def _wake_active(self) -> None:
        with self._lock:
            active = self._active
        if active is not None:
            active.wake()

    def stop_wifi(self) -> None:
        """Stop accepting Wi-Fi connections and end a Wi-Fi stream (the monitor lingers)."""
        self._close_listener(WIFI)
        with self._lock:
            pending = [s for s in self._pending if s.transport == WIFI]
            active = self._active if self._active is not None and self._active.transport == WIFI else None
        for session in pending + ([active] if active else []):
            session.stop()

    def stop(self) -> None:
        """Stop accepting, disconnect the client and remove the virtual monitor."""
        self._close_listener(WIFI)
        self._close_listener(USB)
        with self._lock:
            pending = list(self._pending)
        for session in pending:
            session.stop()
        self.drop_now()

    def drop_usb(self) -> None:
        """The cable is gone: end a USB stream but keep the monitor for the linger time,
        so the device can continue over Wi-Fi without the desktop being rearranged."""
        with self._lock:
            active = self._active if self._active is not None and self._active.transport == USB else None
        if active is not None:
            active.stop()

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
        stopping = self._listeners[USB][2]
        try:
            while not stopping.wait(1.0):
                pass
        finally:
            self.stop()

    def _serve(self, transport: str, listener: socket.socket) -> None:
        stopping = threading.Event()
        thread = threading.Thread(target=self._accept_loop, args=(transport, listener, stopping),
                                  name=f"accept-{transport}", daemon=True)
        self._listeners[transport] = (listener, thread, stopping)
        thread.start()

    def _close_listener(self, transport: str) -> None:
        entry = self._listeners.pop(transport, None)
        if entry is not None:
            _listener, thread, stopping = entry
            stopping.set()
            thread.join(timeout=3.0)

    def _accept_loop(self, transport: str, listener: socket.socket, stopping: threading.Event) -> None:
        try:
            while not stopping.is_set():
                try:
                    sock, address = listener.accept()
                except socket.timeout:
                    continue
                except OSError as error:
                    log.error("accept failed: %s", error)
                    break
                with self._lock:
                    crowded = transport == WIFI and sum(
                        s.transport == WIFI for s in self._pending) >= self.MAX_PENDING_WIFI
                if crowded:
                    log.warning("too many pending Wi-Fi connections; refusing %s", address)
                    sock.close()
                    continue
                log.info("client %s connected (%s)", address, transport)
                session = ClientSession(sock, address, self._manager, self._config, self._session_state,
                                        claim=self._claim, transport=transport, tls=self.tls,
                                        pairing=self._pairing, on_done=self._session_done,
                                        input_control=self.input_control)
                with self._lock:
                    self._pending.add(session)
                session.start()
        finally:
            listener.close()

    def _claim(self, session: ClientSession) -> bool:
        """A valid hello arrived: the newest stream wins (USB<->Wi-Fi switches, half-dead sockets)."""
        with self._lock:
            if session.transport not in self._listeners:
                return False
            self._pending.discard(session)
            previous, self._active = self._active, session
        if previous is not None and previous is not session:
            log.info("%s client replaces the %s client", session.transport, previous.transport)
            previous.stop()
            previous.thread.join(timeout=3.0)
        return True

    def _session_done(self, session: ClientSession) -> None:
        with self._lock:
            self._pending.discard(session)

    def _session_state(self, session: ClientSession, state: str, device: str) -> None:
        with self._lock:
            if session is not self._active:
                return  # not yet claimed, replaced or dropped; the active one reports for itself
            if state == "disconnected":
                self._active = None
        if self._on_client is not None:
            self._on_client(state, device)


def _bind(family: int, address: str, port: int) -> socket.socket:
    listener = socket.socket(family, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6:
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    try:
        listener.bind((address, port))
        listener.listen(8)
    except OSError:
        listener.close()
        raise
    listener.settimeout(0.5)
    return listener
