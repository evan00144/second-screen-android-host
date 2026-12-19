"""Daemon controller and its D-Bus interface (used by the GNOME Quick Settings toggle).

Bus name io.github.evan00144.Extendo, object /io/github/evan00144/Extendo:

    SetEnabled(b)      turn the host on/off (persisted)
    SetAutoLaunch(b)   open the Android app when the tablet is plugged in (persisted)
    Enabled, AutoLaunch (b), State, Device, Detail (s)   read-only properties

State is one of: off, waiting (no tablet), unauthorized (USB debugging prompt
not accepted), connected (tablet plugged in, app not streaming), streaming,
error (Detail says why). Sessions is the number of Mutter ScreenCast sessions
this host owns, so the extension can hide GNOME's screen-sharing indicator
only while nothing else is sharing the screen.

    gdbus call --session -d io.github.evan00144.Extendo -o /io/github/evan00144/Extendo \\
        -m io.github.evan00144.Extendo.SetEnabled false

or simply `extendo off` (see cli.py).
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from gi.repository import Gio, GLib

from . import DBUS_NAME, DBUS_PATH

from .adb import AdbWatcher
from .config import Settings
from .layout import LayoutKeeper
from .mutter import sessions as screencast_sessions
from .server import Host, HostConfig

log = logging.getLogger(__name__)

BUS_NAME = DBUS_NAME
OBJECT_PATH = DBUS_PATH
INTERFACE = DBUS_NAME

INTROSPECTION = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="SetEnabled"><arg name="enabled" type="b" direction="in"/></method>
    <method name="SetAutoLaunch"><arg name="enabled" type="b" direction="in"/></method>
    <property name="Enabled" type="b" access="read"/>
    <property name="AutoLaunch" type="b" access="read"/>
    <property name="State" type="s" access="read"/>
    <property name="Device" type="s" access="read"/>
    <property name="Detail" type="s" access="read"/>
    <property name="Sessions" type="u" access="read"/>
  </interface>
</node>
"""


class Controller:
    """Turns adb device events and client sessions into host on/off decisions.

    The virtual monitor only exists while a tablet streams (plus a short linger
    when just the app closes); unplugging removes it at once.
    """

    def __init__(self, config: HostConfig, settings: Settings, use_adb: bool = True,
                 adb_serial: Optional[str] = None) -> None:
        self._config = config
        self._settings = settings
        self._layout = LayoutKeeper(settings)
        self._host = Host(config, on_client=self._client_changed,
                          on_monitor_ready=self._layout.monitor_ready,
                          on_monitor_removed=self._layout.forget)
        self._adb = AdbWatcher(config.port, adb_serial, self._devices_changed,
                               auto_launch=lambda: self._settings.get("auto_launch")) if use_adb else None
        self._switch_lock = threading.Lock()  # serialises enable/disable
        self._state_lock = threading.Lock()
        self._enabled = False
        self._error = ""
        self._devices: dict[str, str] = {}
        self._client_state = "disconnected"
        self._client_device = ""
        self._published: dict[str, object] = {}
        self._publish_lock = threading.Lock()
        self.on_properties_changed: Optional[Callable[[dict[str, object]], None]] = None
        screencast_sessions.listener = lambda _count: self._publish()

    # ----- control ---------------------------------------------------------

    def start(self) -> None:
        if self._settings.get("enabled"):
            self.set_enabled(True)
        else:
            self._publish()

    def shutdown(self) -> None:
        with self._switch_lock:
            self._stop_locked()

    def set_enabled(self, enabled: bool) -> None:
        self._settings.set("enabled", enabled)
        with self._switch_lock:
            if enabled == self._enabled:
                return
            if enabled:
                self._error = ""
                try:
                    self._host.start()
                except OSError as error:
                    self._error = f"port {self._config.port}: {error.strerror or error}"
                    log.error("cannot listen: %s", self._error)
                    self._publish()
                    return
                self._enabled = True
                if self._adb is not None:
                    if not self._adb.available:
                        self._error = "adb not found (sudo apt install adb)"
                    self._adb.start()
                log.info("host enabled")
            else:
                self._stop_locked()
                log.info("host disabled")
        self._publish()

    def set_auto_launch(self, enabled: bool) -> None:
        self._settings.set("auto_launch", enabled)
        self._publish()

    def _stop_locked(self) -> None:
        self._enabled = False
        if self._adb is not None:
            self._adb.stop(remove_reverse=True)
        self._host.stop()

    # ----- events ----------------------------------------------------------

    def _devices_changed(self, devices: dict[str, str]) -> None:
        with self._state_lock:
            had_device = "device" in self._devices.values()
            self._devices = devices
            has_device = "device" in devices.values()
        if had_device and not has_device and self._enabled:
            # Cable pulled: the tablet cannot come back within the linger time,
            # so remove the virtual monitor now instead of waiting for timeouts.
            log.info("tablet unplugged; removing the virtual monitor")
            threading.Thread(target=self._host.drop_now, name="drop", daemon=True).start()
        self._publish()

    def _client_changed(self, state: str, device: str) -> None:
        with self._state_lock:
            self._client_state = state
            self._client_device = device if state != "disconnected" else ""
        self._publish()

    # ----- properties ------------------------------------------------------

    def properties(self) -> dict[str, object]:
        with self._state_lock:
            devices = dict(self._devices)
            client_state, client_device = self._client_state, self._client_device
        device = client_device
        if not self._enabled:
            state, detail = ("error", self._error) if self._error else ("off", "")
        elif client_state == "streaming":
            state, detail = "streaming", ""
        elif client_state == "connecting":
            state, detail = "connected", "starting the display"
        elif self._adb is None:
            state, detail = "waiting", ""
        elif "device" in devices.values():
            state, detail = "connected", "open the Extendo app on the device"
            device = device or next(s for s, st in devices.items() if st == "device")
        elif "unauthorized" in devices.values():
            state, detail = "unauthorized", "allow USB debugging on the device"
        else:
            state, detail = "waiting", self._error
        return {
            "Enabled": self._enabled, "AutoLaunch": bool(self._settings.get("auto_launch")),
            "State": state, "Device": device, "Detail": detail,
            "Sessions": screencast_sessions.count,
        }

    def _publish(self) -> None:
        with self._publish_lock:
            current = self.properties()
            changed = {key: value for key, value in current.items() if self._published.get(key) != value}
            if not changed:
                return
            self._published = current
            log.info("state: %s", ", ".join(f"{key}={value}" for key, value in changed.items()))
            if self.on_properties_changed is not None:
                self.on_properties_changed(changed)


class DBusService:
    """Exports a Controller on the session bus. Runs on the GLib main loop."""

    def __init__(self, controller: Controller, on_name_lost: Callable[[], None]) -> None:
        self._controller = controller
        self._on_name_lost = on_name_lost
        self._connection: Optional[Gio.DBusConnection] = None
        self._registration = 0
        self._owner_id = 0
        self.ready = threading.Event()  # set once the name is acquired or lost
        self._info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION).interfaces[0]
        controller.on_properties_changed = self._emit_changed

    def start(self) -> None:
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
            self._bus_acquired, self._name_acquired, self._name_lost)

    def stop(self) -> None:
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0
        if self._connection is not None and self._registration:
            self._connection.unregister_object(self._registration)
            self._registration = 0

    def _bus_acquired(self, connection: Gio.DBusConnection, _name: str) -> None:
        self._connection = connection
        self._registration = connection.register_object(
            OBJECT_PATH, self._info, self._method_call, self._get_property, None)

    def _name_acquired(self, _connection, name: str) -> None:
        log.info("D-Bus name %s acquired", name)
        self.ready.set()

    def _name_lost(self, _connection, name: str) -> None:
        log.error("D-Bus name %s unavailable: owned by another instance, or the session bus closed", name)
        self.ready.set()
        self._on_name_lost()

    def _method_call(self, _connection, _sender, _path, _iface, method: str,
                     params: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        if method in ("SetEnabled", "SetAutoLaunch"):
            (value,) = params.unpack()
            action = (self._controller.set_enabled if method == "SetEnabled"
                      else self._controller.set_auto_launch)
            # Switching blocks (threads join, Mutter calls); keep the main loop free.
            threading.Thread(target=action, args=(bool(value),), name=method, daemon=True).start()
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _get_property(self, _connection, _sender, _path, _iface, name: str) -> Optional[GLib.Variant]:
        value = self._controller.properties().get(name)
        if value is None:
            return None
        return _variant(value)

    def _emit_changed(self, changed: dict[str, object]) -> None:
        payload = {key: _variant(value) for key, value in changed.items()}

        def emit() -> bool:
            if self._connection is not None:
                self._connection.emit_signal(
                    None, OBJECT_PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                    GLib.Variant("(sa{sv}as)", (INTERFACE, payload, [])))
            return GLib.SOURCE_REMOVE

        GLib.idle_add(emit)


def _variant(value: object) -> GLib.Variant:
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("u", value)
    return GLib.Variant("s", value)
