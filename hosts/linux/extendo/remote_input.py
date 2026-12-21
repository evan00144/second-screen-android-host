"""Touch, pointer and scroll input from the tablet, injected through Mutter RemoteDesktop.

A RemoteDesktop session is linked to its own ScreenCast session that records the
virtual monitor with RecordMonitor. Nobody consumes that PipeWire stream; it only
gives absolute events a coordinate space (physical pixels of the monitor). Keeping
it apart from the session that owns the monitor means losing it (GNOME closes
monitor streams on layout changes, or the user stops it from the panel) only
disables input until it is recreated.

Events are sent without waiting for replies, in order, on one D-Bus connection, so
the streaming thread never blocks on gnome-shell.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from gi.repository import Gio, GLib

from . import protocol
from .mutter import sessions

log = logging.getLogger(__name__)

RD_BUS = "org.gnome.Mutter.RemoteDesktop"
RD_PATH = "/org/gnome/Mutter/RemoteDesktop"
RD_IFACE = "org.gnome.Mutter.RemoteDesktop"
RD_SESSION_IFACE = "org.gnome.Mutter.RemoteDesktop.Session"
SC_BUS = "org.gnome.Mutter.ScreenCast"
SC_PATH = "/org/gnome/Mutter/ScreenCast"
SC_IFACE = "org.gnome.Mutter.ScreenCast"
SC_SESSION_IFACE = "org.gnome.Mutter.ScreenCast.Session"
SCREENSAVER_BUS = "org.gnome.ScreenSaver"
SCREENSAVER_PATH = "/org/gnome/ScreenSaver"
SCREENSAVER_IFACE = "org.gnome.ScreenSaver"

DEVICE_TOUCHSCREEN = 4
CURSOR_HIDDEN = 0
# linux/input-event-codes.h
BUTTON_CODES = {protocol.POINTER_LEFT: 0x110, protocol.POINTER_RIGHT: 0x111,
                protocol.POINTER_MIDDLE: 0x112}
AXIS_VERTICAL, AXIS_HORIZONTAL = 0, 1
RESTART_BACKOFF_S = 2.0
_CALL_TIMEOUT_MS = 3000


class InputUnavailable(RuntimeError):
    pass


def remote_desktop_supported() -> bool:
    """True when Mutter offers RemoteDesktop with touchscreen support."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        reply = bus.call_sync(RD_BUS, RD_PATH, "org.freedesktop.DBus.Properties", "Get",
                              GLib.Variant("(ss)", (RD_IFACE, "SupportedDeviceTypes")),
                              GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
    except GLib.Error:
        return False
    return bool(int(reply.unpack()[0]) & DEVICE_TOUCHSCREEN)


class InputInjector:
    """One RemoteDesktop session for the virtual monitor; recreated on demand."""

    def __init__(self, connector: Callable[[], Optional[str]],
                 size: Callable[[], tuple[int, int]]) -> None:
        self._connector = connector
        self._size = size
        self._lock = threading.Lock()
        self._bus: Optional[Gio.DBusConnection] = None
        self._rd_path: Optional[str] = None
        self._stream: Optional[str] = None
        self._closed_sub: Optional[int] = None
        self._counted = False
        self._last_attempt = 0.0
        self._touches: set[int] = set()
        self._buttons: set[int] = set()
        self._scroll = [0.0, 0.0]
        self._stopped = False

    # ----- lifecycle -------------------------------------------------------

    @property
    def ready(self) -> bool:
        return self._stream is not None

    def ensure(self) -> bool:
        """Start the session if needed (blocking D-Bus calls, a few ms). Rate-limited."""
        with self._lock:
            if self._stream is not None:
                return True
            if self._stopped:
                return False
            now = time.monotonic()
            if now - self._last_attempt < RESTART_BACKOFF_S:
                return False
            self._last_attempt = now
            try:
                self._start_locked()
            except (GLib.Error, InputUnavailable) as error:
                log.warning("touch input unavailable: %s", getattr(error, "message", error))
                self._teardown_locked(stop=True)
                return False
            return True

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._release_all_locked()
            self._teardown_locked(stop=True)

    def _start_locked(self) -> None:
        connector = self._connector()
        if not connector:
            raise InputUnavailable("the virtual monitor has no connector yet")
        bus = self._bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        sessions.add(1)  # GNOME's sharing indicator counts the RemoteDesktop session
        self._counted = True
        rd_path = self._rd_path = _call(bus, RD_BUS, RD_PATH, RD_IFACE, "CreateSession", None, "(o)")[0]
        self._closed_sub = bus.signal_subscribe(
            RD_BUS, RD_SESSION_IFACE, "Closed", rd_path, None, Gio.DBusSignalFlags.NONE,
            self._handle_closed)
        session_id = _call(bus, RD_BUS, rd_path, "org.freedesktop.DBus.Properties", "Get",
                           GLib.Variant("(ss)", (RD_SESSION_IFACE, "SessionId")), "(v)")[0]
        sc_path = _call(bus, SC_BUS, SC_PATH, SC_IFACE, "CreateSession", GLib.Variant(
            "(a{sv})", ({"remote-desktop-session-id": GLib.Variant("s", session_id)},)), "(o)")[0]
        stream = _call(bus, SC_BUS, sc_path, SC_SESSION_IFACE, "RecordMonitor", GLib.Variant(
            "(sa{sv})", (connector, {"cursor-mode": GLib.Variant("u", CURSOR_HIDDEN)})), "(o)")[0]
        _call(bus, RD_BUS, rd_path, RD_SESSION_IFACE, "Start", None, None)
        self._stream = stream
        log.info("touch input ready on %s (%s)", connector, rd_path)

    def _handle_closed(self, *_args) -> None:
        with self._lock:
            if self._stream is not None:
                log.info("touch input session closed by GNOME; it is recreated on the next touch")
            self._touches.clear()
            self._buttons.clear()
            self._teardown_locked(stop=False)

    def _teardown_locked(self, stop: bool) -> None:
        bus, rd_path = self._bus, self._rd_path
        self._stream = None
        self._rd_path = None
        if bus is not None and self._closed_sub is not None:
            bus.signal_unsubscribe(self._closed_sub)
        self._closed_sub = None
        if stop and bus is not None and rd_path is not None:
            try:
                _call(bus, RD_BUS, rd_path, RD_SESSION_IFACE, "Stop", None, None)
            except GLib.Error:
                pass  # already gone
        if self._counted:
            sessions.add(-1)
            self._counted = False

    # ----- events ----------------------------------------------------------

    def touch(self, event: protocol.Touch) -> None:
        with self._lock:
            if self._stream is None:
                return
            if event.action == protocol.TOUCH_CANCEL:
                self._release_touches_locked()
                return
            if event.action == protocol.TOUCH_UP:
                if event.slot in self._touches:
                    self._touches.discard(event.slot)
                    self._notify("NotifyTouchUp", "(u)", event.slot)
                return
            x, y = self._position(event.x, event.y)
            if event.action == protocol.TOUCH_DOWN:
                if event.slot in self._touches:
                    self._notify("NotifyTouchUp", "(u)", event.slot)
                self._touches.add(event.slot)
                self._notify("NotifyTouchDown", "(sudd)", self._stream, event.slot, x, y)
            elif event.slot in self._touches:
                self._notify("NotifyTouchMotion", "(sudd)", self._stream, event.slot, x, y)

    def pointer(self, event: protocol.Pointer) -> None:
        with self._lock:
            if self._stream is None:
                return
            if event.kind in (protocol.POINTER_MOVE, protocol.POINTER_BUTTON):
                x, y = self._position(event.x, event.y)
                self._notify("NotifyPointerMotionAbsolute", "(sdd)", self._stream, x, y)
            if event.kind == protocol.POINTER_BUTTON:
                code = BUTTON_CODES[event.button]
                if event.pressed == (code in self._buttons):
                    return
                if event.pressed:
                    self._buttons.add(code)
                else:
                    self._buttons.discard(code)
                self._notify("NotifyPointerButton", "(ib)", code, event.pressed)
            elif event.kind == protocol.POINTER_SCROLL:
                # Android reports wheel notches (fractional on high-resolution wheels);
                # positive vertical means "scroll up", Mutter's positive steps scroll down.
                for index, axis, value in ((0, AXIS_VERTICAL, -event.scroll_dy),
                                           (1, AXIS_HORIZONTAL, event.scroll_dx)):
                    self._scroll[index] += value
                    steps = int(self._scroll[index])
                    if steps:
                        self._scroll[index] -= steps
                        self._notify("NotifyPointerAxisDiscrete", "(ui)", axis, steps)

    def release_all(self) -> None:
        """Lift every finger and button (client gone, input disabled, screen locked)."""
        with self._lock:
            self._release_all_locked()

    def _release_all_locked(self) -> None:
        if self._stream is None:
            self._touches.clear()
            self._buttons.clear()
            return
        self._release_touches_locked()
        for code in sorted(self._buttons):
            self._notify("NotifyPointerButton", "(ib)", code, False)
        self._buttons.clear()

    def _release_touches_locked(self) -> None:
        for slot in sorted(self._touches):
            self._notify("NotifyTouchUp", "(u)", slot)
        self._touches.clear()

    def _position(self, x: float, y: float) -> tuple[float, float]:
        width, height = self._size()
        return min(x * width, width - 0.5), min(y * height, height - 0.5)

    def _notify(self, method: str, signature: str, *args) -> None:
        # No callback: GDBus sends with NO_REPLY_EXPECTED and never blocks.
        self._bus.call(RD_BUS, self._rd_path, RD_SESSION_IFACE, method,
                       GLib.Variant(signature, args), None, Gio.DBusCallFlags.NO_AUTO_START,
                       -1, None, None)


class ScreenLock:
    """Tracks whether the GNOME session is locked (input is dropped while it is)."""

    def __init__(self, on_change: Optional[Callable[[bool], None]] = None) -> None:
        self._on_change = on_change
        self.locked = False
        self._bus: Optional[Gio.DBusConnection] = None
        self._subscription: Optional[int] = None

    def start(self) -> None:
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            self._subscription = self._bus.signal_subscribe(
                SCREENSAVER_BUS, SCREENSAVER_IFACE, "ActiveChanged", SCREENSAVER_PATH, None,
                Gio.DBusSignalFlags.NONE, self._handle_changed)
            reply = self._bus.call_sync(SCREENSAVER_BUS, SCREENSAVER_PATH, SCREENSAVER_IFACE,
                                        "GetActive", None, GLib.VariantType("(b)"),
                                        Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
            self.locked = bool(reply.unpack()[0])
        except GLib.Error as error:
            log.warning("cannot watch the screen lock (%s); touch input stays allowed", error.message)

    def stop(self) -> None:
        if self._bus is not None and self._subscription is not None:
            self._bus.signal_unsubscribe(self._subscription)
        self._subscription = None

    def _handle_changed(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        locked = bool(params.unpack()[0])
        if locked != self.locked:
            self.locked = locked
            log.info("screen %s; touch input %s", "locked" if locked else "unlocked",
                     "paused" if locked else "resumed")
            if self._on_change is not None:
                self._on_change(locked)


def _call(bus: Gio.DBusConnection, name: str, path: str, iface: str, method: str,
          params: Optional[GLib.Variant], reply_type: Optional[str]):
    result = bus.call_sync(name, path, iface, method, params,
                           GLib.VariantType(reply_type) if reply_type else None,
                           Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
    return result.unpack() if result is not None else ()
