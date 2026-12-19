"""Keep `adb reverse tcp:PORT tcp:PORT` installed while the host runs.

The reverse mapping is lost whenever the tablet is unplugged or adbd restarts,
so a background thread re-applies it when it disappears.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from typing import Optional

log = logging.getLogger(__name__)

CHECK_INTERVAL_S = 3.0


class AdbReverseKeeper:
    def __init__(self, port: int, serial: Optional[str] = None) -> None:
        self._port = port
        self._serial = serial
        self._adb = shutil.which("adb")
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="adb-reverse", daemon=True)
        self._last_state: Optional[str] = None

    def start(self) -> None:
        if self._adb is None:
            log.warning("adb not found; run `adb reverse tcp:%d tcp:%d` yourself", self._port, self._port)
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _command(self, *args: str) -> subprocess.CompletedProcess:
        command = [self._adb]
        if self._serial:
            command += ["-s", self._serial]
        return subprocess.run(command + list(args), capture_output=True, text=True, timeout=10)

    def _report(self, state: str, message: str, *args) -> None:
        if state != self._last_state:
            (log.info if state == "ok" else log.warning)(message, *args)
            self._last_state = state

    def _run(self) -> None:
        rule = f"tcp:{self._port}"
        while not self._stop.is_set():
            try:
                listing = self._command("reverse", "--list")
                if listing.returncode == 0 and f"{rule} {rule}" in listing.stdout:
                    self._report("ok", "adb reverse %s active", rule)
                else:
                    result = self._command("reverse", rule, rule)
                    if result.returncode == 0:
                        self._report("ok", "adb reverse %s installed", rule)
                    else:
                        detail = (result.stderr or result.stdout).strip().splitlines()
                        self._report(
                            "error:" + (detail[-1] if detail else "?"),
                            "adb reverse failed: %s (is the tablet connected and USB debugging authorized?)",
                            detail[-1] if detail else "unknown error")
            except (OSError, subprocess.TimeoutExpired) as error:
                self._report("error:exec", "adb failed: %s", error)
            self._stop.wait(CHECK_INTERVAL_S)
