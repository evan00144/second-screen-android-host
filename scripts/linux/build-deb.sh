#!/usr/bin/env bash
# Build the Extendo Debian package (Architecture: all) from this checkout.
#   scripts/linux/build-deb.sh [--apk PATH] [--out DIR]
# --apk bundles the Android app as /usr/share/extendo/extendo.apk.
# Needs only dpkg-deb; files are owned by root via --root-owner-group (no fakeroot).
set -euo pipefail
umask 022
repo="$(cd "$(dirname "$0")/../.." && pwd)"
apk=""
out="$repo/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --apk) apk="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    -h|--help) sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
command -v dpkg-deb >/dev/null || { echo "dpkg-deb not found" >&2; exit 1; }
[ -z "$apk" ] || [ -f "$apk" ] || { echo "APK not found: $apk" >&2; exit 1; }

meta() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$repo/version.json" "$1"; }
version="$(meta version)"
package="$(meta packageName)"
bus="$(meta dbusName)"
uuid="$(meta gnomeExtensionUuid)"
host_version="$(PYTHONPATH="$repo/hosts/linux" python3 -c 'import extendo; print(extendo.__version__)')"
[ "$host_version" = "$version" ] || {
  echo "version mismatch: version.json $version, host $host_version" >&2; exit 1; }
homepage="https://github.com/evan00144/second-screen-android-host"

root="$(mktemp -d)"
chmod 755 "$root"
trap 'rm -rf -- "$root"' EXIT
lib="$root/usr/lib/$package"
doc="$root/usr/share/doc/$package"
ext="$root/usr/share/gnome-shell/extensions/$uuid"
mkdir -p "$lib/extendo" "$root/usr/bin" "$root/usr/lib/systemd/user" \
         "$root/usr/share/dbus-1/services" "$ext" "$doc" "$root/DEBIAN"

install -m 644 "$repo"/hosts/linux/extendo/*.py "$lib/extendo/"
cp -r "$repo/hosts/linux/gnome-extension/$uuid/." "$ext/"
find "$ext" -type d -exec chmod 755 {} + ; find "$ext" -type f -exec chmod 644 {} +

for entry in "extendo-host:extendo" "extendo:extendo.cli"; do
  cat >"$root/usr/bin/${entry%%:*}" <<EOF
#!/bin/sh
export PYTHONPATH="/usr/lib/$package\${PYTHONPATH:+:\$PYTHONPATH}"
exec /usr/bin/python3 -m ${entry#*:} "\$@"
EOF
  chmod 755 "$root/usr/bin/${entry%%:*}"
done

cat >"$root/usr/lib/systemd/user/$package.service" <<EOF
[Unit]
Description=Extendo host (Android device as a second display)
Documentation=$homepage
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=dbus
BusName=$bus
ExecStart=/usr/bin/extendo-host
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF

cat >"$root/usr/share/dbus-1/services/$bus.service" <<EOF
[D-BUS Service]
Name=$bus
Exec=/bin/false
SystemdService=$package.service
EOF

if [ -n "$apk" ]; then
  mkdir -p "$root/usr/share/$package"
  install -m 644 "$apk" "$root/usr/share/$package/extendo.apk"
fi

install -m 644 "$repo/README.md" "$doc/README.md"
cat >"$doc/copyright" <<EOF
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Extendo
Source: $homepage

Files: *
Copyright: evan00144
License: none
 The upstream repository does not include a license file.
EOF

cat >"$root/DEBIAN/control" <<EOF
Package: $package
Version: $version
Architecture: all
Maintainer: evan00144 <evan00144@users.noreply.github.com>
Installed-Size: $(du -sk --exclude=DEBIAN "$root" | cut -f1)
Depends: python3 (>= 3.10), python3-gi, gir1.2-glib-2.0, gir1.2-gstreamer-1.0,
 gstreamer1.0-plugins-base, gstreamer1.0-pipewire,
 gstreamer1.0-plugins-extra | gstreamer1.0-plugins-bad | gstreamer1.0-plugins-ugly,
 adb, openssl, gnome-shell (>= 50)
Recommends: gstreamer1.0-plugins-ugly, avahi-daemon
Section: video
Priority: optional
Homepage: $homepage
Description: Extend your workspace: use an Android device as a second display
 Extendo turns an Android tablet or phone into an extra GNOME monitor over USB.
 The host creates a virtual monitor through Mutter, encodes it with
 GStreamer (VA-API, or x264 as a fallback) and streams it over adb reverse
 to the Extendo Android app. Includes a user systemd service, the extendo
 CLI and a GNOME Quick Settings toggle.
EOF

cat >"$root/DEBIAN/postinst" <<EOF
#!/bin/sh
set -e
if [ "\$1" = configure ]; then
    # Start the host in every graphical session; only on first install so an
    # administrator's "systemctl --global disable" survives upgrades.
    if [ -z "\$2" ]; then
        systemctl --global enable $package.service >/dev/null 2>&1 || true
    fi
    for unit in /home/*/.config/systemd/user/$package.service; do
        [ -f "\$unit" ] || continue
        echo "extendo: \$unit overrides the packaged service;" >&2
        echo "         remove that dev install with scripts/linux/install.sh --remove" >&2
    done
    cat <<'MSG'
Extendo is installed. For each desktop user:
  1. Log out and back in (starts extendo.service and loads the GNOME extension).
  2. gnome-extensions enable $uuid
  3. Install the Android app: adb install /usr/share/$package/extendo.apk
MSG
fi
exit 0
EOF

cat >"$root/DEBIAN/prerm" <<EOF
#!/bin/sh
set -e
if [ "\$1" = remove ]; then
    systemctl --global disable $package.service >/dev/null 2>&1 || true
    echo "extendo: running hosts stop when their users log out" >&2
fi
exit 0
EOF
chmod 755 "$root/DEBIAN/postinst" "$root/DEBIAN/prerm"

mkdir -p "$out"
deb="$out/${package}_${version}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "$root" "$deb" >/dev/null
echo "built $deb"
