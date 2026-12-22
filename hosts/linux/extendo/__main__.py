"""extendo-host, the Extendo daemon for Linux (GNOME Wayland): `python3 -m extendo --help`."""

from __future__ import annotations

import argparse
import logging
import faulthandler
import shutil
import signal
import sys
import threading

from . import __version__
from gi.repository import Gio, GLib, Gst  # version pinned in __init__
from .config import Settings
from .mutter import MutterUnavailable, VirtualMonitor
from .pipeline import PipelineError, available_encoders
from .server import HostConfig
from .service import Controller, DBusService

log = logging.getLogger("extendo")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="extendo-host",
        description="Extendo: extend a GNOME desktop onto an Android device over USB (adb reverse) or Wi-Fi.")
    parser.add_argument("--port", type=int, default=5000, help="USB port, reached through adb reverse")
    parser.add_argument("--lan-port", type=int, default=5001,
                        help="Wi-Fi port (TLS, paired devices only; used when Wi-Fi is turned on)")
    parser.add_argument("--lan-idr-interval-ms", type=int, default=1000,
                        help="keyframe interval over Wi-Fi (default 1000)")
    parser.add_argument("--width", type=int, help="fixed virtual monitor width (default: match tablet aspect)")
    parser.add_argument("--height", type=int, help="fixed virtual monitor height")
    parser.add_argument("--max-width", type=int, default=1920, help="limit when matching the tablet (default 1920)")
    parser.add_argument("--max-height", type=int, default=1200, help="limit when matching the tablet (default 1200)")
    parser.add_argument("--fps", type=int, default=60, help="target frame rate (default 60)")
    parser.add_argument("--capture-fps", type=int, default=0,
                        help="virtual monitor refresh rate asked from Mutter; 0 = 1.5 x --fps, "
                             "which Mutter's frame pacing needs to deliver --fps (default 0)")
    parser.add_argument("--bitrate", type=int, default=8_000_000, help="bits per second (default 8000000)")
    parser.add_argument("--encoder", choices=["auto", "va", "x264"], default="auto",
                        help="auto = VA-API hardware, falling back to x264")
    parser.add_argument("--codec", choices=["auto", "h264", "h265"], default="auto",
                        help="auto = H.265 when the tablet prefers it and a hardware encoder exists")
    parser.add_argument("--idr-interval-ms", type=int, default=250,
                        help="periodic IDR interval for fast recovery (default 250)")
    parser.add_argument("--refresh-ms", type=int, default=33,
                        help="re-send the last frame after this much idle time; 0 disables (default 33)")
    parser.add_argument("--refresh-count", type=int, default=3,
                        help="re-send the last frame this many times after a change; "
                             "0 = keep re-sending while idle (default 3)")
    parser.add_argument("--min-bitrate", type=int, default=1_500_000,
                        help="lowest bitrate the Wi-Fi rate control may choose (default 1500000)")
    parser.add_argument("--linger", type=float, default=10.0,
                        help="seconds to keep the virtual monitor after the app closes while the "
                             "tablet stays plugged in (unplugging removes it at once; default 10)")
    parser.add_argument("--cursor", choices=["embedded", "hidden"], default="embedded")
    parser.add_argument("--no-adb", action="store_true", help="do not manage adb reverse")
    parser.add_argument("--no-dbus", action="store_true",
                        help="do not export the D-Bus control interface")
    parser.add_argument("--adb-serial", help="adb device serial when several are connected")
    parser.add_argument("--check", action="store_true", help="check prerequisites and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if (args.width is None) != (args.height is None):
        parser.error("--width and --height must be given together")
    if args.width is not None and (args.width % 2 or args.height % 2 or args.width < 320 or args.height < 240):
        parser.error("--width/--height must be even and at least 320x240")
    if not 1 <= args.fps <= 240:
        parser.error("--fps must be in 1..240")
    if args.capture_fps and not args.fps <= args.capture_fps <= 240:
        parser.error("--capture-fps must be 0 or in --fps..240")
    if args.bitrate < 100_000:
        parser.error("--bitrate must be at least 100000")
    if args.refresh_ms < 0 or args.idr_interval_ms <= 0 or args.lan_idr_interval_ms <= 0:
        parser.error("--refresh-ms must be >= 0 and the keyframe intervals > 0")
    if args.refresh_count < 0:
        parser.error("--refresh-count must be >= 0")
    if not 100_000 <= args.min_bitrate <= args.bitrate:
        parser.error("--min-bitrate must be in 100000..--bitrate")
    if args.lan_port == args.port:
        parser.error("--lan-port must differ from --port")
    return args


def ufw_active() -> bool:
    try:
        with open("/etc/ufw/ufw.conf") as conf:
            return any(line.strip().lower() == "enabled=yes" for line in conf)
    except OSError:
        return False


def check_prerequisites(lan_port: int = 5001) -> bool:
    ok = True
    print(f"extendo-host {__version__} ({Gst.version_string()})")
    try:
        print(f"  Mutter ScreenCast API: v{VirtualMonitor.api_version()}")
    except MutterUnavailable as error:
        print(f"  Mutter ScreenCast API: MISSING - {error}")
        ok = False
    if Gst.ElementFactory.find("pipewiresrc") is None:
        print("  pipewiresrc: MISSING - install gstreamer1.0-pipewire")
        ok = False
    else:
        print("  pipewiresrc: ok")
    encoders = available_encoders()
    print(f"  encoders: {', '.join(encoders) if encoders else 'NONE'}")
    if "va" not in encoders:
        print("    hint: sudo apt install gstreamer1.0-plugins-bad  (VA-API hardware encoding)")
    if not encoders:
        ok = False
    hevc = available_encoders("h265")
    print(f"  H.265 encoders: {', '.join(hevc) if hevc else 'none (H.264 only)'}")
    print(f"  openssl (Wi-Fi TLS): {'ok' if shutil.which('openssl') else 'MISSING - sudo apt install openssl'}")
    try:
        avahi = Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
            GLib.Variant("(s)", ("org.freedesktop.Avahi",)), None, Gio.DBusCallFlags.NONE, 2000,
            None).unpack()[0]
    except GLib.Error:
        avahi = False
    print(f"  avahi (Wi-Fi discovery): {'ok' if avahi else 'not running - devices need the address typed in'}")
    if ufw_active():
        note = " (Wi-Fi is on)" if Settings().get("wifi") else " (Wi-Fi is off)"
        print(f"  firewall: ufw is active{note} - for Wi-Fi run: sudo ufw allow {lan_port}/tcp")
    return ok


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname).1s %(name)s: %(message)s",
        datefmt="%H:%M:%S")
    Gst.init(None)
    if args.check:
        return 0 if check_prerequisites(args.lan_port) else 1

    # D-Bus signals and GStreamer bus watches are dispatched on this loop.
    loop = GLib.MainLoop()
    threading.Thread(target=loop.run, name="glib-main", daemon=True).start()

    config = HostConfig(
        port=args.port, width=args.width, height=args.height,
        max_width=args.max_width, max_height=args.max_height, fps=args.fps, capture_fps=args.capture_fps,
        bitrate=args.bitrate, encoder=args.encoder, idr_interval_ms=args.idr_interval_ms,
        refresh_ms=args.refresh_ms, refresh_count=args.refresh_count, linger_s=args.linger,
        cursor_mode=args.cursor, lan_port=args.lan_port,
        lan_idr_interval_ms=args.lan_idr_interval_ms, min_bitrate=args.min_bitrate,
        codec=args.codec)
    try:
        try:
            VirtualMonitor.api_version()
        except MutterUnavailable as error:
            if not error.transient:
                raise
            # Each connection probes again, so a briefly busy gnome-shell is not fatal.
            log.warning("%s; continuing", error)
        controller = Controller(config, Settings(), use_adb=not args.no_adb, adb_serial=args.adb_serial)
    except (MutterUnavailable, PipelineError) as error:
        log.error("%s", error)
        return 1

    stopping = threading.Event()
    exit_code = [0]

    def request_stop(signum, _frame):
        log.info("stopping (signal %d)", signum)
        stopping.set()

    def name_lost():
        exit_code[0] = 1
        stopping.set()

    service = None if args.no_dbus else DBusService(controller, on_name_lost=name_lost)
    # `kill -USR1 <pid>` prints every thread's stack, even if one holds the GIL.
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    log.info("extendo-host %s", __version__)
    try:
        if service is not None:
            GLib.idle_add(lambda: service.start() and False)
            service.ready.wait(10.0)
        if not stopping.is_set():
            controller.start()
        while not stopping.wait(1.0):
            pass
    finally:
        controller.shutdown()
        if service is not None:
            service.stop()
        loop.quit()
    return exit_code[0]


if __name__ == "__main__":
    sys.exit(main())
