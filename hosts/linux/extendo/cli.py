"""`extendo`: control the running extendo-host daemon over D-Bus.

    extendo status              show the host state
    extendo on | off            connect / disconnect the display (persisted)
    extendo auto-launch on|off  open the Android app when the device is plugged in
    extendo wifi on|off         accept paired devices over Wi-Fi
    extendo touch on|off        accept touch, stylus and mouse input from the device
    extendo forget              unpair every Wi-Fi device

The daemon is started on demand through D-Bus activation when it is installed
as a user service (the extendo .deb, or scripts/linux/install.sh from a checkout).
"""

from __future__ import annotations

import argparse
import sys
import time

from gi.repository import Gio, GLib

from . import DBUS_NAME, DBUS_PATH, PRODUCT_NAME, __version__

PROPERTIES = ("State", "Enabled", "AutoLaunch", "Wifi", "Touch", "Input", "Transport", "Device",
              "Detail", "PairingCode", "PairedDevices", "Sessions")
SETTLE_S = 5.0


def _call(bus: Gio.DBusConnection, interface: str, method: str, params) -> GLib.Variant:
    return bus.call_sync(DBUS_NAME, DBUS_PATH, interface, method, params,
                         None, Gio.DBusCallFlags.NONE, 10_000, None)


def _properties(bus: Gio.DBusConnection) -> dict:
    return _call(bus, "org.freedesktop.DBus.Properties", "GetAll",
                 GLib.Variant("(s)", (DBUS_NAME,))).unpack()[0]


def _settled(values: dict, command: str | None, value: str | None) -> bool:
    if command == "on":
        return values.get("Enabled") is True and values.get("State") != "off"
    if command == "off":
        return values.get("Enabled") is False and values.get("State") == "off"
    if command == "auto-launch":
        return values.get("AutoLaunch") is (value == "on")
    if command == "wifi":
        return values.get("Wifi") is (value == "on")
    if command == "touch":
        return values.get("Touch") is (value == "on")
    if command == "forget":
        return values.get("PairedDevices") == 0
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="extendo", description=f"Control the {PRODUCT_NAME} host.")
    parser.add_argument("--version", action="version", version=f"extendo {__version__}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("status", help="show the host state (default)")
    commands.add_parser("on", help="connect the display")
    commands.add_parser("off", help="disconnect the display")
    auto = commands.add_parser("auto-launch", help="open the Android app when the device is plugged in")
    auto.add_argument("value", choices=["on", "off"])
    wifi = commands.add_parser("wifi", help="accept paired devices over Wi-Fi")
    wifi.add_argument("value", choices=["on", "off"])
    touch = commands.add_parser("touch", help="accept touch, stylus and mouse input from the device")
    touch.add_argument("value", choices=["on", "off"])
    commands.add_parser("forget", help="unpair every Wi-Fi device")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if args.command in ("on", "off"):
            _call(bus, DBUS_NAME, "SetEnabled", GLib.Variant("(b)", (args.command == "on",)))
        elif args.command == "auto-launch":
            _call(bus, DBUS_NAME, "SetAutoLaunch", GLib.Variant("(b)", (args.value == "on",)))
        elif args.command == "wifi":
            _call(bus, DBUS_NAME, "SetWifi", GLib.Variant("(b)", (args.value == "on",)))
        elif args.command == "touch":
            _call(bus, DBUS_NAME, "SetTouch", GLib.Variant("(b)", (args.value == "on",)))
        elif args.command == "forget":
            _call(bus, DBUS_NAME, "ForgetDevices", None)
        # The daemon applies switches asynchronously; wait until it reports the result.
        value = getattr(args, "value", None)
        deadline = time.monotonic() + SETTLE_S
        values = _properties(bus)
        while not _settled(values, args.command, value) and time.monotonic() < deadline:
            time.sleep(0.1)
            values = _properties(bus)
    except GLib.Error as error:
        print(f"extendo: cannot reach {DBUS_NAME}: {error.message}", file=sys.stderr)
        print("Is the host running? Try `systemctl --user start extendo.service`; from a source "
              "checkout, install it with scripts/linux/install.sh.", file=sys.stderr)
        return 1
    for name in PROPERTIES:
        if name in values:
            print(f"{name:<11} {values[name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
