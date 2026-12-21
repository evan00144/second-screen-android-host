"""Announce the Wi-Fi port as `_extendo._tcp` through Avahi (D-Bus), so devices find the host.

Optional: without avahi-daemon the device falls back to the last address it used
or an address typed in by hand. The announcement follows avahi-daemon restarts.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

AVAHI = "org.freedesktop.Avahi"
SERVICE_TYPE = "_extendo._tcp"
IF_UNSPEC = -1
PROTO_INET = 0  # IPv4 only: link-local IPv6 answers need scope ids the app cannot use
ENTRY_GROUP_ESTABLISHED = 2
ENTRY_GROUP_COLLISION = 3
ENTRY_GROUP_FAILURE = 4


class MdnsPublisher:
    def __init__(self, name: str, port: int, txt: dict[str, str]) -> None:
        self._name = name
        self._port = port
        self._txt = txt
        self._lock = threading.Lock()
        self._watch = 0
        self._bus: Optional[Gio.DBusConnection] = None
        self._group: Optional[str] = None
        self._signal = 0
        self._renames = 0

    def start(self) -> None:
        with self._lock:
            if self._watch:
                return
            self._watch = Gio.bus_watch_name(Gio.BusType.SYSTEM, AVAHI, Gio.BusNameWatcherFlags.NONE,
                                             self._appeared, self._vanished)

    def stop(self) -> None:
        with self._lock:
            watch, self._watch = self._watch, 0
        if watch:
            Gio.bus_unwatch_name(watch)
        self._withdraw()

    # Name-watch callbacks run on the GLib main loop.

    def _appeared(self, bus: Gio.DBusConnection, _name: str, _owner: str) -> None:
        self._bus = bus
        try:
            self._publish()
        except GLib.Error as error:
            log.warning("mDNS announcement failed: %s", error.message)

    def _vanished(self, _bus, _name: str) -> None:
        if self._group is not None:
            log.info("avahi-daemon went away; mDNS announcement paused")
        self._forget_group()

    def _call(self, path: str, interface: str, method: str, params, reply: str) -> GLib.Variant:
        return self._bus.call_sync(AVAHI, path, interface, method, params, GLib.VariantType(reply),
                                   Gio.DBusCallFlags.NONE, 5000, None)

    def _publish(self) -> None:
        (path,) = self._call("/", f"{AVAHI}.Server", "EntryGroupNew", None, "(o)").unpack()
        self._group = path
        self._signal = self._bus.signal_subscribe(
            AVAHI, f"{AVAHI}.EntryGroup", "StateChanged", path, None,
            Gio.DBusSignalFlags.NONE, self._state_changed)
        txt = [f"{key}={value}".encode() for key, value in self._txt.items()]
        self._call(path, f"{AVAHI}.EntryGroup", "AddService",
                   GLib.Variant("(iiussssqaay)", (IF_UNSPEC, PROTO_INET, 0, self._name, SERVICE_TYPE,
                                                  "", "", self._port, txt)), "()")
        self._call(path, f"{AVAHI}.EntryGroup", "Commit", None, "()")
        log.info("mDNS: announcing '%s' (%s) on port %d", self._name, SERVICE_TYPE, self._port)

    def _state_changed(self, _bus, _sender, _path, _iface, _signal, params: GLib.Variant) -> None:
        state, error = params.unpack()
        if state == ENTRY_GROUP_FAILURE or (state == ENTRY_GROUP_COLLISION and self._renames >= 5):
            log.warning("mDNS announcement failed: %s", error)
            return
        if state != ENTRY_GROUP_COLLISION:
            if state == ENTRY_GROUP_ESTABLISHED:
                log.debug("mDNS announcement established")
            return
        self._renames += 1
        try:
            (name,) = self._call("/", f"{AVAHI}.Server", "GetAlternativeServiceName",
                                 GLib.Variant("(s)", (self._name,)), "(s)").unpack()
            log.info("mDNS name '%s' is taken; using '%s'", self._name, name)
            self._name = name
            self._withdraw()
            self._publish()
        except GLib.Error as error:
            log.warning("mDNS rename failed: %s", error.message)

    def _withdraw(self) -> None:
        group = self._group
        if group is not None and self._bus is not None:
            try:
                self._call(group, f"{AVAHI}.EntryGroup", "Free", None, "()")
            except GLib.Error:
                pass
        self._forget_group()

    def _forget_group(self) -> None:
        if self._signal and self._bus is not None:
            self._bus.signal_unsubscribe(self._signal)
        self._signal = 0
        self._group = None
