"""Persistent user settings: $XDG_CONFIG_HOME/extendo/config.json (default ~/.config)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"))


def default_path() -> Path:
    return _config_home() / "extendo" / "config.json"


def legacy_path() -> Path:
    """Settings file of development builds made before the Extendo rename."""
    return _config_home() / "second-screen" / "config.json"


def import_legacy(path: Path, legacy: Path) -> bool:
    """Copy pre-rename settings once when the new file does not exist yet.

    The old file is left in place as a backup; nothing is ever deleted.
    """
    if path.exists() or not legacy.is_file():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        shutil.copy2(legacy, temporary)
        temporary.replace(path)
    except OSError as error:
        log.warning("cannot import settings from %s: %s", legacy, error)
        return False
    log.info("imported settings from %s (the old file is kept)", legacy)
    return True


class Settings:
    """Small JSON-backed store; every change is written atomically."""

    # wifi: accept paired devices over the network (off until the user turns it on).
    # paired: [{"name", "token_sha256", "paired_at"}], see pairing.py.
    # touch: accept touch, stylus and mouse input from the device.
    DEFAULTS = {"enabled": True, "auto_launch": True, "wifi": False, "touch": True,
                "layouts": {}, "paired": []}

    def __init__(self, path: Optional[Path] = None) -> None:
        if path is None:
            path = default_path()
            import_legacy(path, legacy_path())
        self._path = path
        self._lock = threading.Lock()
        self._data = dict(self.DEFAULTS, layouts={}, paired=[])
        try:
            loaded = json.loads(self._path.read_text())
        except FileNotFoundError:
            loaded = {}
        except (OSError, ValueError) as error:
            log.warning("ignoring unreadable %s: %s", self._path, error)
            loaded = {}
        if isinstance(loaded, dict):
            for key, default in self.DEFAULTS.items():
                if isinstance(loaded.get(key), type(default)):
                    self._data[key] = loaded[key]

    def get(self, key: str) -> Any:
        with self._lock:
            return self._data[key]

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if self._data.get(key) == value:
                return
            self._data[key] = value
            self._save_locked()

    def layout(self, key: str) -> Optional[list]:
        with self._lock:
            return self._data["layouts"].get(key)

    def set_layout(self, key: str, layout: list) -> None:
        with self._lock:
            if self._data["layouts"].get(key) == layout:
                return
            self._data["layouts"][key] = layout
            self._save_locked()

    def _save_locked(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n")
            temporary.replace(self._path)
        except OSError as error:
            log.warning("cannot save %s: %s", self._path, error)
