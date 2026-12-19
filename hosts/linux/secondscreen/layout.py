"""Remember where the user put the virtual monitor and put it back next time.

GNOME does not store an arrangement for virtual monitors: each new Meta-N
monitor is placed at a default position. The layout is saved per set of
physical monitors (docked and undocked arrangements differ) and per virtual
monitor size, and is restored with a temporary ApplyMonitorsConfig as soon as
the virtual monitor appears, before the cursor stream exists, so restoring
does not interrupt streaming.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from gi.repository import Gio, GLib

from .config import Settings
from .mutter import DISPLAY_BUS_NAME, DISPLAY_PATH

log = logging.getLogger(__name__)

VIRTUAL = "@virtual"
METHOD_TEMPORARY = 1
SAVE_DELAY_MS = 1000
_CALL_TIMEOUT_MS = 5_000


def _current_modes(state) -> dict[str, tuple]:
    """connector -> current mode tuple (id, width, height, refresh, preferred scale, scales, props)."""
    modes = {}
    for spec, monitor_modes, _props in state[1]:
        for mode in monitor_modes:
            if mode[6].get("is-current"):
                modes[spec[0]] = mode
    return modes


def snapshot(state, virtual: str) -> Optional[tuple[str, list]]:
    """Return (key, layout) for the current state, or None if `virtual` is not shown."""
    logical = state[2]
    enabled = {spec[0] for entry in logical for spec in entry[5]}
    mode = _current_modes(state).get(virtual)
    if virtual not in enabled or mode is None:
        return None
    key = ",".join(sorted(enabled - {virtual})) + f"|{mode[1]}x{mode[2]}"
    layout = [{
        "x": int(x), "y": int(y), "scale": float(scale), "transform": int(transform),
        "primary": bool(primary),
        "monitors": sorted(VIRTUAL if spec[0] == virtual else spec[0] for spec in specs),
    } for x, y, scale, transform, primary, specs, _props in logical]
    layout.sort(key=lambda entry: (entry["x"], entry["y"]))
    return key, layout


def build_config(state, virtual: str, layout: list) -> Optional[list]:
    """Logical-monitor list for ApplyMonitorsConfig, or None if `layout` no longer fits."""
    modes = _current_modes(state)
    enabled = {spec[0] for entry in state[2] for spec in entry[5]}
    covered: set[str] = set()
    config = []
    for entry in layout:
        monitors = []
        for name in entry["monitors"]:
            connector = virtual if name == VIRTUAL else name
            mode = modes.get(connector)
            if mode is None:
                return None
            if not any(abs(entry["scale"] - scale) < 1e-3 for scale in mode[5]):
                return None  # resolution changed since the layout was saved
            monitors.append((connector, mode[0], {}))
            covered.add(connector)
        config.append((entry["x"], entry["y"], entry["scale"], entry["transform"],
                       entry["primary"], monitors))
    return config if covered == enabled else None


class LayoutKeeper:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._bus: Optional[Gio.DBusConnection] = None
        self._connector: Optional[str] = None
        self._subscription: Optional[int] = None
        self._save_source: Optional[int] = None

    def monitor_ready(self, connector: str) -> None:
        """Restore the saved arrangement for `connector`, then start tracking changes."""
        self.forget()
        bus = self._bus = self._bus or Gio.bus_get_sync(Gio.BusType.SESSION)
        self._restore(connector)
        with self._lock:
            self._connector = connector
            # Delivered on the default main context, i.e. the glib-main thread.
            self._subscription = bus.signal_subscribe(
                DISPLAY_BUS_NAME, DISPLAY_BUS_NAME, "MonitorsChanged", DISPLAY_PATH, None,
                Gio.DBusSignalFlags.NONE, self._monitors_changed)

    def forget(self) -> None:
        """Stop tracking (call before the virtual monitor is removed)."""
        with self._lock:
            self._connector = None
            if self._subscription is not None:
                self._bus.signal_unsubscribe(self._subscription)
                self._subscription = None
            if self._save_source is not None:
                GLib.source_remove(self._save_source)
                self._save_source = None

    def _restore(self, connector: str) -> None:
        for attempt in range(2):
            state = self._state()
            found = snapshot(state, connector)
            if found is None:
                return
            key, current = found
            saved = self._settings.layout(key)
            if saved is None or saved == current:
                log.info("no saved layout to restore for %s (%s)", connector, key)
                return
            config = build_config(state, connector, saved)
            if config is None:
                log.info("saved layout for %s no longer fits the monitors; not restoring", key)
                return
            try:
                self._bus.call_sync(
                    DISPLAY_BUS_NAME, DISPLAY_PATH, DISPLAY_BUS_NAME, "ApplyMonitorsConfig",
                    GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})",
                                 (state[0], METHOD_TEMPORARY, config, {})),
                    None, Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS)
            except GLib.Error as error:
                # A concurrent change bumps the serial; one retry with fresh state.
                log.warning("restoring the monitor layout failed (attempt %d): %s",
                            attempt + 1, error.message)
                continue
            log.info("restored the saved position of %s (%s)", connector, key)
            return

    def _monitors_changed(self, *_args) -> None:
        with self._lock:
            if self._connector is None:
                return
            if self._save_source is not None:
                GLib.source_remove(self._save_source)
            self._save_source = GLib.timeout_add(SAVE_DELAY_MS, self._save)

    def _save(self) -> bool:
        with self._lock:
            self._save_source = None
            connector = self._connector
        if connector is None:
            return GLib.SOURCE_REMOVE
        try:
            found = snapshot(self._state(), connector)
        except GLib.Error as error:
            log.debug("cannot read the monitor layout: %s", error.message)
            return GLib.SOURCE_REMOVE
        if found is not None:
            key, layout = found
            if self._settings.layout(key) != layout:
                self._settings.set_layout(key, layout)
                log.info("saved the position of %s for %s", connector, key)
        return GLib.SOURCE_REMOVE

    def _state(self):
        return self._bus.call_sync(
            DISPLAY_BUS_NAME, DISPLAY_PATH, DISPLAY_BUS_NAME, "GetCurrentState", None,
            None, Gio.DBusCallFlags.NONE, _CALL_TIMEOUT_MS).unpack()
