"""Event-driven adb integration: `adb track-devices` instead of polling.

adbd pushes the device list whenever it changes, so plugging the tablet in
installs `adb reverse` (and optionally opens the Android app) at once, and
unplugging is reported immediately so the host can drop the virtual monitor
without waiting for a socket timeout.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from typing import Callable, Optional

from . import ANDROID_PACKAGE

log = logging.getLogger(__name__)

APP_COMPONENT = f"{ANDROID_PACKAGE}/.MainActivity"
RESTART_BACKOFF_S = (0.5, 1.0, 2.0, 5.0)


def is_network_serial(serial: str) -> bool:
    """Wireless debugging serials: `192.168.1.5:41977` or `adb-XYZ._adb-tls-connect._tcp`."""
    return ":" in serial or "._adb" in serial


def parse_device_list(payload: str) -> dict[str, str]:
    """Parse one `track-devices` message body: `serial\\tstate` per line."""
    devices = {}
    for line in payload.splitlines():
        serial, _, state = line.partition("\t")
        if serial and state:
            devices[serial] = state.split()[0]
    return devices


class AdbWatcher:
    """Tracks adb devices; prepares each newly usable device for streaming.

    `on_change(devices)` is called with {serial: state} (states: device,
    unauthorized, offline, ...) from the watcher thread whenever the set changes.
    """

    def __init__(self, port: int, serial: Optional[str],
                 on_change: Callable[[dict[str, str]], None],
                 auto_launch: Callable[[], bool],
                 skip_reverse: Callable[[str], bool] = lambda _serial: False) -> None:
        self._port = port
        self._skip_reverse = skip_reverse
        self._serial = serial
        self._on_change = on_change
        self._auto_launch = auto_launch
        self._adb = shutil.which("adb")
        self._stop = threading.Event()
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self.devices: dict[str, str] = {}

    @property
    def available(self) -> bool:
        return self._adb is not None

    def start(self) -> None:
        if self._adb is None:
            log.warning("adb not found; run `adb reverse tcp:%d tcp:%d` yourself", self._port, self._port)
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="adb-watch", daemon=True)
        self._thread.start()

    def stop(self, remove_reverse: bool = True) -> None:
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if remove_reverse:
            for serial, state in self.devices.items():
                if state == "device":
                    self._adb_run(serial, "reverse", "--remove", f"tcp:{self._port}")
        self._update({})

    def refresh(self) -> None:
        """Re-apply the reverse rule to every device (after skip_reverse changed)."""
        for serial, state in dict(self.devices).items():
            if state == "device":
                threading.Thread(target=self._prepare, args=(serial, False),
                                 name=f"adb-refresh-{serial}", daemon=True).start()

    # ----- watcher thread --------------------------------------------------

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                self._process = subprocess.Popen(
                    [self._adb, "track-devices"], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            except OSError as error:
                log.warning("cannot run adb: %s", error)
            else:
                received = self._read_messages(self._process)
                self._process.wait()
                if received:
                    attempt = 0
            if self._stop.is_set():
                break
            # adb server restarted or died: devices are unknown until it is back.
            self._update({})
            delay = RESTART_BACKOFF_S[min(attempt, len(RESTART_BACKOFF_S) - 1)]
            attempt += 1
            self._stop.wait(delay)

    def _read_messages(self, process: subprocess.Popen) -> bool:
        stream = process.stdout
        received = False
        while not self._stop.is_set():
            header = stream.read(4)
            if len(header) < 4:
                return received
            try:
                length = int(header, 16)
            except ValueError:
                log.warning("unexpected adb track-devices output %r", header)
                return received
            payload = stream.read(length).decode("utf-8", "replace") if length else ""
            received = True
            devices = parse_device_list(payload)
            if self._serial:
                devices = {s: st for s, st in devices.items() if s == self._serial}
            self._update(devices)
        return received

    def _update(self, devices: dict[str, str]) -> None:
        previous, self.devices = self.devices, devices
        if devices == previous:
            return
        for serial, state in devices.items():
            if previous.get(serial) != state:
                log.info("adb device %s: %s", serial, state)
                if state == "device" and not self._stop.is_set():
                    threading.Thread(target=self._prepare, args=(serial,),
                                     name=f"adb-prepare-{serial}", daemon=True).start()
        for serial in previous.keys() - devices.keys():
            log.info("adb device %s: gone", serial)
        self._on_change(dict(devices))

    def _prepare(self, serial: str, launch: bool = True) -> None:
        rule = f"tcp:{self._port}"
        if self._skip_reverse(serial):
            # Wireless debugging while Wi-Fi mode is on: the app connects directly, which
            # is faster than tunnelling through adb, so do not offer the adb path.
            self._adb_run(serial, "reverse", "--remove", rule)
            log.info("%s is a wireless adb device; the app uses Wi-Fi directly", serial)
        else:
            result = self._adb_run(serial, "reverse", rule, rule)
            if result is None or result.returncode != 0:
                detail = ((result.stderr or result.stdout).strip() if result else "") or "unknown error"
                log.warning("adb reverse on %s failed: %s", serial, detail)
                return
            log.info("adb reverse %s installed on %s", rule, serial)
        if launch and self._auto_launch():
            # Skip when the app is already in front: relaunching it pauses and
            # resumes the activity, which costs a reconnect. Otherwise use the
            # launcher intent (brings an existing task forward instead of stacking
            # a second activity); WAKEUP is a no-op when the screen is on.
            package = APP_COMPONENT.split("/")[0]
            result = self._adb_run(
                serial, "shell",
                "dumpsys activity activities 2>/dev/null | grep -q "
                f"'topResumedActivity=.*{package}/' && echo running || "
                "{ input keyevent KEYCODE_WAKEUP; am start -a android.intent.action.MAIN "
                f"-c android.intent.category.LAUNCHER -n {APP_COMPONENT} >/dev/null && echo opened; }}")
            outcome = result.stdout.strip() if result is not None else ""
            if outcome:
                log.info("Android app on %s: %s", serial, outcome)
            else:
                log.warning("cannot open %s on %s; is the Extendo app installed? "
                            "(adb install extendo-<version>.apk)", APP_COMPONENT, serial)

    def _adb_run(self, serial: str, *args: str) -> Optional[subprocess.CompletedProcess]:
        try:
            return subprocess.run([self._adb, "-s", serial, *args], capture_output=True,
                                  text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as error:
            log.warning("adb %s on %s failed: %s", args[0], serial, error)
            return None
