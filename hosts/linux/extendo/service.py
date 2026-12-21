"""Daemon controller and its D-Bus interface (used by the GNOME Quick Settings toggle).

Bus name io.github.evan00144.Extendo, object /io/github/evan00144/Extendo:

    SetEnabled(b)      turn the host on/off (persisted)
    SetAutoLaunch(b)   open the Android app when the tablet is plugged in (persisted)
    SetWifi(b)         accept paired devices over the network (persisted)
    SetTouch(b)        accept touch/stylus/mouse input from the device (persisted)
    ForgetDevices()    unpair every Wi-Fi device
    CancelPairing()    hide the pairing code
    Enabled, AutoLaunch, Wifi, Touch (b), State, Device, Detail, Transport (s)   read-only properties
    Input (s)          touch input right now: on, off, locked, unavailable (not supported
                       by this GNOME), or "" while nothing streams with input
    PairingCode, PairingDevice (s), PairedDevices (u)   Wi-Fi pairing state

State is one of: off, waiting (no tablet), unauthorized (USB debugging prompt
not accepted), connected (tablet plugged in, app not streaming), streaming,
error (Detail says why). Transport is "usb" or "wifi" while a client streams.
PairingCode is the 6-digit code to type on the device ("" when none is shown).
Sessions is the number of Mutter ScreenCast and RemoteDesktop sessions
this host owns, so the extension can hide GNOME's screen-sharing indicator
only while nothing else is sharing the screen.

    gdbus call --session -d io.github.evan00144.Extendo -o /io/github/evan00144/Extendo \\
        -m io.github.evan00144.Extendo.SetEnabled false

or simply `extendo off` (see cli.py).
"""

from __future__ import annotations

import logging
import socket
import threading
from typing import Callable, Optional

from gi.repository import Gio, GLib

from . import DBUS_NAME, DBUS_PATH

from .adb import AdbWatcher, is_network_serial
from .config import Settings
from .layout import LayoutKeeper
from .mdns import MdnsPublisher
from .mutter import sessions as screencast_sessions
from .pairing import PairingManager
from .remote_input import InputInjector, ScreenLock, remote_desktop_supported
from .server import Host, HostConfig, InputControl
from .tls import TlsIdentity, TlsUnavailable

log = logging.getLogger(__name__)

BUS_NAME = DBUS_NAME
OBJECT_PATH = DBUS_PATH
INTERFACE = DBUS_NAME

INTROSPECTION = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="SetEnabled"><arg name="enabled" type="b" direction="in"/></method>
    <method name="SetAutoLaunch"><arg name="enabled" type="b" direction="in"/></method>
    <method name="SetWifi"><arg name="enabled" type="b" direction="in"/></method>
    <method name="SetTouch"><arg name="enabled" type="b" direction="in"/></method>
    <method name="ForgetDevices"/>
    <method name="CancelPairing"/>
    <property name="Enabled" type="b" access="read"/>
    <property name="AutoLaunch" type="b" access="read"/>
    <property name="Wifi" type="b" access="read"/>
    <property name="Touch" type="b" access="read"/>
    <property name="Input" type="s" access="read"/>
    <property name="State" type="s" access="read"/>
    <property name="Device" type="s" access="read"/>
    <property name="Detail" type="s" access="read"/>
    <property name="Transport" type="s" access="read"/>
    <property name="PairingCode" type="s" access="read"/>
    <property name="PairingDevice" type="s" access="read"/>
    <property name="PairedDevices" type="u" access="read"/>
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
        self._pairing = PairingManager(settings, on_change=self._publish)
        self._input: Optional[InputControl] = None
        self._screen_lock: Optional[ScreenLock] = None
        if remote_desktop_supported():
            self._input = InputControl(_make_injector, enabled=bool(settings.get("touch")))
            self._input.on_state = lambda _state: self._publish()
            self._screen_lock = ScreenLock(on_change=self._locked_changed)
        else:
            log.warning("Mutter RemoteDesktop with touch is not available; touch input is off")
        self._host = Host(config, on_client=self._client_changed,
                          on_monitor_ready=self._layout.monitor_ready,
                          on_monitor_removed=self._layout.forget, pairing=self._pairing,
                          input_control=self._input)
        self._adb = AdbWatcher(config.port, adb_serial, self._devices_changed,
                               auto_launch=lambda: self._settings.get("auto_launch"),
                               skip_reverse=self._skip_reverse) if use_adb else None
        self._mdns: Optional[MdnsPublisher] = None
        self._wifi_error = ""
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
        if self._screen_lock is not None:
            self._screen_lock.start()
            self._host.set_locked(self._screen_lock.locked)
        if self._settings.get("enabled"):
            self.set_enabled(True)
        else:
            self._publish()

    def shutdown(self) -> None:
        with self._switch_lock:
            self._stop_locked()
        if self._screen_lock is not None:
            self._screen_lock.stop()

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
                if self._settings.get("wifi"):
                    self._start_wifi_locked()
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

    def set_wifi(self, enabled: bool) -> None:
        self._settings.set("wifi", enabled)
        with self._switch_lock:
            if self._enabled:
                if enabled:
                    self._start_wifi_locked()
                else:
                    self._stop_wifi_locked()
                if self._adb is not None:
                    self._adb.refresh()
        self._publish()

    def set_touch(self, enabled: bool) -> None:
        self._settings.set("touch", enabled)
        self._host.set_touch(enabled)
        self._publish()

    def _locked_changed(self, locked: bool) -> None:
        self._host.set_locked(locked)
        self._publish()

    def forget_devices(self) -> None:
        self._pairing.forget_all()
        # A paired device that is streaming over Wi-Fi now has a revoked token.
        if self._host.active_transport == "wifi":
            self._host.stop_wifi()
            with self._switch_lock:
                if self._enabled and self._settings.get("wifi"):
                    self._start_wifi_locked()

    def cancel_pairing(self) -> None:
        self._pairing.cancel()

    def _skip_reverse(self, serial: str) -> bool:
        return bool(self._settings.get("wifi")) and is_network_serial(serial)

    def _start_wifi_locked(self) -> None:
        self._wifi_error = ""
        try:
            if self._host.tls is None:
                self._host.tls = TlsIdentity()
            self._host.start_wifi()
        except (OSError, TlsUnavailable) as error:
            detail = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
            self._wifi_error = f"Wi-Fi port {self._config.lan_port}: {detail}"
            log.error("cannot accept Wi-Fi connections: %s", self._wifi_error)
            return
        if self._mdns is None:
            self._mdns = MdnsPublisher(
                f"Extendo on {socket.gethostname()}", self._config.lan_port,
                {"v": "1", "id": self._host.tls.fingerprint_hex[:16]})
        self._mdns.start()

    def _stop_wifi_locked(self) -> None:
        if self._mdns is not None:
            self._mdns.stop()
        self._host.stop_wifi()
        self._pairing.cancel()
        self._wifi_error = ""

    def _stop_locked(self) -> None:
        self._enabled = False
        if self._mdns is not None:
            self._mdns.stop()
        self._pairing.cancel()
        if self._adb is not None:
            self._adb.stop(remove_reverse=True)
        self._host.stop()

    # ----- events ----------------------------------------------------------

    def _devices_changed(self, devices: dict[str, str]) -> None:
        wifi = self._host.wifi_running
        with self._state_lock:
            had_device = self._has_cable(self._devices, wifi)
            self._devices = devices
            has_device = self._has_cable(devices, wifi)
        if had_device and not has_device and self._enabled:
            if wifi:
                # The device may carry on over Wi-Fi: end only a USB stream and keep the
                # monitor for the linger time so the switch does not rearrange the desktop.
                log.info("tablet unplugged; ending the USB stream (Wi-Fi can take over)")
                threading.Thread(target=self._host.drop_usb, name="drop-usb", daemon=True).start()
            else:
                # Cable pulled: the tablet cannot come back within the linger time,
                # so remove the virtual monitor now instead of waiting for timeouts.
                log.info("tablet unplugged; removing the virtual monitor")
                threading.Thread(target=self._host.drop_now, name="drop", daemon=True).start()
        self._publish()

    @staticmethod
    def _has_cable(devices: dict[str, str], wifi: bool) -> bool:
        # With Wi-Fi mode on, wireless-adb devices carry no stream, so only cables count.
        return any(state == "device" and not (wifi and is_network_serial(serial))
                   for serial, state in devices.items())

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
        wifi_on = self._enabled and self._host.wifi_running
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
            state, detail = "waiting", self._error or self._wifi_error
            if not detail and wifi_on:
                detail = "plug in over USB, or open the Extendo app on the same Wi-Fi"
        if self._enabled and self._wifi_error and state != "streaming" and not detail:
            detail = self._wifi_error
        return {
            "Enabled": self._enabled, "AutoLaunch": bool(self._settings.get("auto_launch")),
            "Wifi": bool(self._settings.get("wifi")),
            "Touch": bool(self._settings.get("touch")),
            "Input": self._input.state if self._input is not None else "unavailable",
            "State": state, "Device": device, "Detail": detail,
            "Transport": self._host.active_transport if client_state != "disconnected" else "",
            "PairingCode": self._pairing.code, "PairingDevice": self._pairing.code_device,
            "PairedDevices": len(self._pairing.devices()),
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
        setters = {"SetEnabled": self._controller.set_enabled,
                   "SetAutoLaunch": self._controller.set_auto_launch,
                   "SetWifi": self._controller.set_wifi,
                   "SetTouch": self._controller.set_touch}
        actions = {"ForgetDevices": self._controller.forget_devices,
                   "CancelPairing": self._controller.cancel_pairing}
        if method in setters or method in actions:
            args = (bool(params.unpack()[0]),) if method in setters else ()
            action = setters.get(method) or actions[method]
            # Switching blocks (threads join, Mutter calls); keep the main loop free.
            threading.Thread(target=action, args=args, name=method, daemon=True).start()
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


def _make_injector(display) -> InputInjector:
    return InputInjector(lambda: display.connector, lambda: (display.width, display.height))


def _variant(value: object) -> GLib.Variant:
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("u", value)
    return GLib.Variant("s", value)
