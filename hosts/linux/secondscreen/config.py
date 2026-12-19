"""Persistent user settings: ~/.config/second-screen/config.json."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)


def default_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "second-screen" / "config.json"


class Settings:
    """Small JSON-backed store; every change is written atomically."""

    DEFAULTS = {"enabled": True, "auto_launch": True, "layouts": {}}

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or default_path()
        self._lock = threading.Lock()
        self._data = dict(self.DEFAULTS, layouts={})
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
