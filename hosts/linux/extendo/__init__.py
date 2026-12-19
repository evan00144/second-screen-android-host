"""Extendo host for Linux (GNOME Wayland): use an Android device as a second display over USB."""

import gi

gi.require_version("Gst", "1.0")

__version__ = "0.22.0-linux"

# Product identity. tests/test_branding.py checks these against version.json, the
# Android build, the GNOME extension and the installer.
PRODUCT_NAME = "Extendo"
ANDROID_PACKAGE = "io.github.evan00144.extendo"
DBUS_NAME = "io.github.evan00144.Extendo"
DBUS_PATH = "/io/github/evan00144/Extendo"
