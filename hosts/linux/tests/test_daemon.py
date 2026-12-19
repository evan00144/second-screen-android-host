import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from secondscreen.adb import parse_device_list  # noqa: E402
from secondscreen.config import Settings  # noqa: E402
from secondscreen.layout import VIRTUAL, build_config, snapshot  # noqa: E402


def _mode(mode_id, width, height, scales, current=True):
    return (mode_id, width, height, 60.0, 1.0, scales, {"is-current": current} if current else {})


def _state(serial=7, meta=(0, 0), hdmi=(1920, 120), meta_size=(1920, 1200)):
    monitors = [
        (("HDMI-1", "DHI", "24", "x"), [_mode("1920x1080@60", 1920, 1080, [1.0, 2.0])], {}),
        (("Meta-0", "MetaVendor", "Virtual", "0"),
         [_mode("v@60", *meta_size, [1.0, 2.0])], {}),
    ]
    logical = [
        (*meta, 1.0, 0, False, [("Meta-0", "MetaVendor", "Virtual", "0")], {}),
        (*hdmi, 1.0, 0, True, [("HDMI-1", "DHI", "24", "x")], {}),
    ]
    return (serial, monitors, logical, {})


class AdbParseTest(unittest.TestCase):
    def test_states(self):
        self.assertEqual(parse_device_list("HA2KT1DY\tdevice\nABC\tunauthorized\n"),
                         {"HA2KT1DY": "device", "ABC": "unauthorized"})
        self.assertEqual(parse_device_list(""), {})


class LayoutTest(unittest.TestCase):
    def test_snapshot_key_and_entries(self):
        key, layout = snapshot(_state(), "Meta-0")
        self.assertEqual(key, "HDMI-1|1920x1200")
        self.assertEqual(layout[0]["monitors"], [VIRTUAL])
        self.assertEqual((layout[1]["x"], layout[1]["y"], layout[1]["primary"]), (1920, 120, True))

    def test_snapshot_without_virtual(self):
        self.assertIsNone(snapshot(_state(), "Meta-1"))

    def test_build_config_maps_virtual_to_new_connector(self):
        _key, saved = snapshot(_state(meta=(0, 0), hdmi=(1920, 120)), "Meta-0")
        state = _state(meta=(1920, 0), hdmi=(0, 0))
        config = build_config(state, "Meta-0", saved)
        self.assertEqual(config[0], (0, 0, 1.0, 0, False, [("Meta-0", "v@60", {})]))
        self.assertEqual(config[1][:2], (1920, 120))

    def test_build_config_rejects_unsupported_scale(self):
        _key, saved = snapshot(_state(), "Meta-0")
        saved[1]["scale"] = 1.5
        self.assertIsNone(build_config(_state(), "Meta-0", saved))

    def test_build_config_rejects_missing_monitor(self):
        _key, saved = snapshot(_state(), "Meta-0")
        saved[1]["monitors"] = ["DP-2"]
        self.assertIsNone(build_config(_state(), "Meta-0", saved))


class SettingsTest(unittest.TestCase):
    def test_round_trip_and_bad_types(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"enabled": "yes", "auto_launch": False}))
            settings = Settings(path)
            self.assertTrue(settings.get("enabled"))  # wrong type -> default
            self.assertFalse(settings.get("auto_launch"))
            settings.set_layout("k", [{"x": 1}])
            self.assertEqual(Settings(path).layout("k"), [{"x": 1}])


if __name__ == "__main__":
    unittest.main()
