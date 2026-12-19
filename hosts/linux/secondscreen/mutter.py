"""GNOME Mutter virtual monitor via the org.gnome.Mutter.ScreenCast D-Bus API.

RecordVirtual creates a real extended monitor (the Linux counterpart of the
Windows IddCx driver). Its mode is negotiated from the PipeWire consumer caps,
so the monitor takes whatever size the GStreamer pipeline requests. Mutter
removes the monitor automatically when the session stops or this process dies.

The pointer is never drawn into RecordVirtual frames (GNOME mutter#2142), and
pointer-only motion produces no new frame there. A second session therefore
records the virtual monitor again with RecordMonitor, which embeds the cursor
and repaints on pointer motion. The RecordVirtual stream must stay connected
(it owns the monitor and its mode) and must itself use the embedded cursor
mode, otherwise Mutter does not repaint the cursor on that monitor.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

BUS_NAME = "org.gnome.Mutter.ScreenCast"
ROOT_PATH = "/org/gnome/Mutter/ScreenCast"
ROOT_IFACE = "org.gnome.Mutter.ScreenCast"
SESSION_IFACE = "org.gnome.Mutter.ScreenCast.Session"
STREAM_IFACE = "org.gnome.Mutter.ScreenCast.Stream"
DISPLAY_BUS_NAME = "org.gnome.Mutter.DisplayConfig"
DISPLAY_PATH = "/org/gnome/Mutter/DisplayConfig"

CURSOR_MODES = {"hidden": 0, "embedded": 1, "metadata": 2}
_CALL_TIMEOUT_MS = 5_000


class MutterUnavailable(RuntimeError):
    """The session bus has no usable Mutter ScreenCast service."""

    def __init__(self, message: str, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class VirtualMonitor:
    """A Mutter ScreenCast session owning one virtual monitor, plus an optional
    second session that records that monitor with the cursor embedded."""

    def __init__(self, cursor_mode: str = "embedded",
                 on_closed: Optional[Callable[[], None]] = None,
                 on_cursor_closed: Optional[Callable[[], None]] = None) -> None:
        if cursor_mode not in CURSOR_MODES:
            raise ValueError(f"unknown cursor mode {cursor_mode!r}")
        self._cursor_mode = CURSOR_MODES[cursor_mode]
        self._on_closed = on_closed
        self._on_cursor_closed = on_cursor_closed
        self._bus: Optional[Gio.DBusConnection] = None
        self._session_path: Optional[str] = None
        self._cursor_session_path: Optional[str] = None
        self._subscriptions: list[int] = []
        self._closed_subscriptions: dict[str, int] = {}
        self._node_ready = threading.Event()
        self._cursor_node_ready = threading.Event()
        self._closed = threading.Event()
        self._known_connectors: set[str] = set()
        self.node_id: Optional[int] = None
        self.cursor_node_id: Optional[int] = None
        self.connector: Optional[str] = None

    @property
    def wants_cursor_stream(self) -> bool:
        return self._cursor_mode != CURSOR_MODES["hidden"]

    @staticmethod
    def api_version() -> int:
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            reply = bus.call_sync(
                BUS_NAME, ROOT_PATH, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", (ROOT_IFACE, "Version")),
                GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
        except GLib.Error as error:
            if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT):
                # gnome-shell can stall for a while during monitor reconfiguration
                # (for example right after a virtual monitor was removed).
                raise MutterUnavailable(
                    f"gnome-shell did not answer the ScreenCast query in time ({error.message})",
                    transient=True) from None
            raise MutterUnavailable(
                "org.gnome.Mutter.ScreenCast is not available; a GNOME Wayland session is required "
                f"({error.message})") from None
        return int(reply.unpack()[0])

    def start(self, timeout_s: float = 5.0) -> int:
        """Create the virtual monitor and return its PipeWire node ID."""
        if self.api_version() < 4:
            raise MutterUnavailable("Mutter ScreenCast API v4+ is required for virtual monitors")
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        if self.wants_cursor_stream:
            self._known_connectors = self._connectors()
        self._session_path = self._create_session()

        properties = {
            "cursor-mode": GLib.Variant("u", self._cursor_mode),
            "is-platform": GLib.Variant("b", True),
        }
        stream_path = self._call(
            self._session_path, SESSION_IFACE, "RecordVirtual",
            GLib.Variant("(a{sv})", (properties,)), "(o)")[0]
        self._subscriptions.append(self._bus.signal_subscribe(
            BUS_NAME, STREAM_IFACE, "PipeWireStreamAdded", stream_path, None,
            Gio.DBusSignalFlags.NONE, self._handle_stream_added))

        self._call(self._session_path, SESSION_IFACE, "Start", None, "()")
        if not self._node_ready.wait(timeout_s):
            self.stop()
            raise MutterUnavailable("Mutter did not publish a PipeWire stream for the virtual monitor")
        log.info("virtual monitor session %s -> PipeWire node %d", self._session_path, self.node_id)
        return self.node_id

    def start_cursor_stream(self, timeout_s: float = 3.0) -> Optional[int]:
        """Record the virtual monitor with the cursor embedded; return its node ID.

        Call after the RecordVirtual stream is being consumed: Mutter only adds
        the monitor once that stream has negotiated a format. Returns None when
        the monitor or stream cannot be found, so callers can fall back to the
        cursor-less RecordVirtual stream.
        """
        if not self.wants_cursor_stream or self._bus is None or self._session_path is None:
            return None
        self._cursor_node_ready.clear()
        self.cursor_node_id = None
        if self.connector is not None and self.connector not in self._connectors():
            self.connector = None
        deadline = time.monotonic() + timeout_s
        while self.connector is None and time.monotonic() < deadline:
            new = self._connectors() - self._known_connectors
            if new:
                self.connector = sorted(new)[0]
            else:
                time.sleep(0.05)
        if self.connector is None:
            log.warning("virtual monitor did not appear in DisplayConfig; cursor will be missing")
            return None
        try:
            self._cursor_session_path = self._create_session()
            stream_path = self._call(
                self._cursor_session_path, SESSION_IFACE, "RecordMonitor",
                GLib.Variant("(sa{sv})", (self.connector, {
                    "cursor-mode": GLib.Variant("u", self._cursor_mode)})), "(o)")[0]
            self._subscriptions.append(self._bus.signal_subscribe(
                BUS_NAME, STREAM_IFACE, "PipeWireStreamAdded", stream_path, None,
                Gio.DBusSignalFlags.NONE, self._handle_cursor_stream_added))
            self._call(self._cursor_session_path, SESSION_IFACE, "Start", None, "()")
        except GLib.Error as error:
            log.warning("RecordMonitor(%s) failed, cursor will be missing: %s",
                        self.connector, error.message)
            self._stop_session(self._cursor_session_path)
            self._cursor_session_path = None
            return None
        if not self._cursor_node_ready.wait(max(0.5, deadline - time.monotonic())):
            log.warning("Mutter did not publish the cursor stream; cursor will be missing")
            self._stop_session(self._cursor_session_path)
            self._cursor_session_path = None
            return None
        log.info("cursor stream for %s -> PipeWire node %d", self.connector, self.cursor_node_id)
        return self.cursor_node_id

    def stop(self) -> None:
        bus = self._bus
        # Stop the RecordMonitor session first so it never outlives its monitor.
        sessions = [self._cursor_session_path, self._session_path]
        self._session_path = self._cursor_session_path = None
        if bus is None:
            return
        for subscription in [*self._subscriptions, *self._closed_subscriptions.values()]:
            bus.signal_unsubscribe(subscription)
        self._subscriptions.clear()
        self._closed_subscriptions.clear()
        # Stop both even after a Closed signal: Mutter may have closed only one of
        # them, and Stop on an already closed session just fails harmlessly.
        for session_path in sessions:
            self._stop_session(session_path)
        self._closed.set()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def _create_session(self) -> str:
        session_path = self._call(
            ROOT_PATH, ROOT_IFACE, "CreateSession",
            GLib.Variant("(a{sv})", ({},)), "(o)")[0]
        self._closed_subscriptions[session_path] = self._bus.signal_subscribe(
            BUS_NAME, SESSION_IFACE, "Closed", session_path, None,
            Gio.DBusSignalFlags.NONE, self._handle_closed)
        return session_path

    def _stop_session(self, session_path: Optional[str]) -> None:
        if not session_path:
            return
        subscription = self._closed_subscriptions.pop(session_path, None)
        if subscription is not None:
            self._bus.signal_unsubscribe(subscription)
        try:
            self._call(session_path, SESSION_IFACE, "Stop", None, "()")
        except GLib.Error as error:
            log.debug("Session.Stop failed (already closed?): %s", error.message)

    def _connectors(self) -> set[str]:
        reply = self._bus.call_sync(
            DISPLAY_BUS_NAME, DISPLAY_PATH, DISPLAY_BUS_NAME, "GetCurrentState", None,
            None, Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
        return {monitor[0][0] for monitor in reply.unpack()[1]}

    def _call(self, path: str, iface: str, method: str,
              args: Optional[GLib.Variant], reply_type: str) -> tuple:
        reply = self._bus.call_sync(
            BUS_NAME, path, iface, method, args, GLib.VariantType(reply_type),
            Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
        return reply.unpack()

    # Signal callbacks run on the GLib main-loop thread.
    def _handle_stream_added(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        self.node_id = int(params.unpack()[0])
        self._node_ready.set()

    def _handle_cursor_stream_added(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        self.cursor_node_id = int(params.unpack()[0])
        self._cursor_node_ready.set()

    def _handle_closed(self, _conn, _sender, path, *_args) -> None:
        if self._closed.is_set():
            return
        if path is not None and path == self._cursor_session_path:
            # Mutter ends RecordMonitor streams when the monitor layout changes; the
            # virtual monitor itself is still there, so only the cursor stream is lost.
            log.info("Mutter closed the cursor stream session (monitor layout changed?)")
            subscription = self._closed_subscriptions.pop(path, None)
            if subscription is not None:
                self._bus.signal_unsubscribe(subscription)
            self._cursor_session_path = None
            if self._on_cursor_closed is not None:
                self._on_cursor_closed()
            return
        log.warning("Mutter closed the screencast session (virtual monitor removed)")
        self._closed.set()
        if self._on_closed is not None:
            self._on_closed()
