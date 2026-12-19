"""Product identity must agree across version.json, the host, the Android app,
the GNOME extension and the installer; legacy settings must migrate safely."""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

LINUX = Path(__file__).resolve().parents[1]
REPO = LINUX.parents[1]
sys.path.insert(0, str(LINUX))

import extendo  # noqa: E402
from extendo import adb, cli, config, service  # noqa: E402

META = json.loads((REPO / "version.json").read_text())
EXT_DIR = LINUX / "gnome-extension" / META["gnomeExtensionUuid"]


class IdentityTest(unittest.TestCase):
    def test_host_constants_match_metadata(self):
        self.assertEqual(extendo.PRODUCT_NAME, META["productName"])
        self.assertEqual(extendo.__version__, META["version"])
        self.assertEqual(extendo.ANDROID_PACKAGE, META["androidPackage"])
        self.assertEqual(extendo.DBUS_NAME, META["dbusName"])
        self.assertEqual(extendo.DBUS_PATH, "/" + META["dbusName"].replace(".", "/"))
        self.assertEqual(service.BUS_NAME, META["dbusName"])
        self.assertEqual(service.INTERFACE, META["dbusName"])
        self.assertEqual(adb.APP_COMPONENT, META["androidPackage"] + "/.MainActivity")

    def test_android_build_uses_metadata(self):
        gradle = (REPO / "apps/android/app/build.gradle").read_text()
        self.assertIn(f"namespace '{META['androidPackage']}'", gradle)
        self.assertIn("applicationId releaseMetadata.androidPackage", gradle)
        sources = REPO / "apps/android/app/src/main/java" / Path(*META["androidPackage"].split("."))
        main = (sources / "MainActivity.java").read_text()
        self.assertIn(f"package {META['androidPackage']};", main)
        manifest = (REPO / "apps/android/app/src/main/AndroidManifest.xml").read_text()
        self.assertIn('android:label="@string/app_name"', manifest)

    def test_extension_matches_metadata(self):
        metadata = json.loads((EXT_DIR / "metadata.json").read_text())
        self.assertEqual(metadata["uuid"], META["gnomeExtensionUuid"])
        self.assertEqual(metadata["name"], META["productName"])
        source = (EXT_DIR / "extension.js").read_text()
        self.assertIn(f"const BUS_NAME = '{extendo.DBUS_NAME}';", source)
        self.assertIn(f"const OBJECT_PATH = '{extendo.DBUS_PATH}';", source)
        self.assertTrue((EXT_DIR / "icons/extendo-symbolic.svg").is_file())

    def test_extension_proxy_matches_daemon_interface(self):
        source = (EXT_DIR / "extension.js").read_text()
        for name in re.findall(r'<(?:method|property) name="(\w+)"', service.INTROSPECTION):
            self.assertIn(f'name="{name}"', source)

    def test_installer_matches_metadata(self):
        script = (REPO / "scripts/linux/install.sh").read_text()
        self.assertIn(f'UUID="{META["gnomeExtensionUuid"]}"', script)
        self.assertIn(f'BUS="{META["dbusName"]}"', script)
        self.assertIn(f'UNIT_NAME="{META["packageName"]}.service"', script)


class LegacySettingsTest(unittest.TestCase):
    def test_imports_once_and_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
            legacy = Path(home) / "second-screen" / "config.json"
            legacy.parent.mkdir()
            legacy.write_text(json.dumps({"enabled": False, "layouts": {"k": [1]}}))
            settings = config.Settings()
            self.assertEqual(config.default_path(), Path(home) / "extendo" / "config.json")
            self.assertFalse(settings.get("enabled"))
            self.assertEqual(settings.layout("k"), [1])
            self.assertTrue(legacy.is_file())
            settings.set("enabled", True)
            legacy.write_text(json.dumps({"enabled": False}))
            self.assertTrue(config.Settings().get("enabled"), "existing new settings must win")
            self.assertFalse(json.loads(legacy.read_text())["enabled"], "legacy file untouched")

    def test_explicit_path_skips_import(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
            legacy = Path(home) / "second-screen" / "config.json"
            legacy.parent.mkdir()
            legacy.write_text("{}")
            config.Settings(Path(home) / "other.json")
            self.assertFalse(config.default_path().exists())


class CliTest(unittest.TestCase):
    def test_parse(self):
        self.assertIsNone(cli.parse_args([]).command)
        self.assertEqual(cli.parse_args(["off"]).command, "off")
        self.assertEqual(cli.parse_args(["auto-launch", "on"]).value, "on")

    def test_settled(self):
        self.assertFalse(cli._settled({"Enabled": True, "State": "off"}, "on", None))
        self.assertTrue(cli._settled({"Enabled": True, "State": "waiting"}, "on", None))
        self.assertFalse(cli._settled({"Enabled": False, "State": "streaming"}, "off", None))
        self.assertTrue(cli._settled({"Enabled": False, "State": "off"}, "off", None))
        self.assertTrue(cli._settled({"AutoLaunch": False}, "auto-launch", "off"))
        self.assertTrue(cli._settled({}, None, None))


if __name__ == "__main__":
    unittest.main()
