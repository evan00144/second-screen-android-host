#!/usr/bin/env bash
# Install the Linux host as a systemd user service plus the GNOME Quick Settings toggle.
#
#   scripts/linux/install-host.sh            install / update (re-run after moving the repo)
#   scripts/linux/install-host.sh --remove   uninstall
#
# The service runs from this checkout (no copy), starts with the graphical
# session, and is also D-Bus activated when the toggle is used.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST_DIR="$REPO/hosts/linux"
UUID="second-screen@secondscreen.io"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
UNIT="$UNIT_DIR/second-screen.service"
DBUS_FILE="$DATA_DIR/dbus-1/services/io.secondscreen.Host.service"
EXT_DIR="$DATA_DIR/gnome-shell/extensions/$UUID"

disable_extension() {
    gnome-extensions disable "$UUID" 2>/dev/null || true
}

if [[ "${1:-}" == "--remove" ]]; then
    systemctl --user disable --now second-screen.service 2>/dev/null || true
    disable_extension
    rm -f "$UNIT" "$DBUS_FILE"
    rm -rf "$EXT_DIR"
    systemctl --user daemon-reload
    echo "Removed. Settings are kept in ${XDG_CONFIG_HOME:-$HOME/.config}/second-screen/."
    exit 0
fi

PYTHONPATH="$HOST_DIR" python3 -m secondscreen --check

mkdir -p "$UNIT_DIR" "$(dirname "$DBUS_FILE")" "$EXT_DIR"

cat > "$UNIT" <<EOF
[Unit]
Description=Second Screen host (Android tablet as an extra GNOME monitor)
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=dbus
BusName=io.secondscreen.Host
Environment=PYTHONPATH=$HOST_DIR
ExecStart=/usr/bin/python3 -m secondscreen
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF

cat > "$DBUS_FILE" <<EOF
[D-BUS Service]
Name=io.secondscreen.Host
Exec=/bin/false
SystemdService=second-screen.service
EOF

cp "$HOST_DIR/gnome-extension/$UUID/"{metadata.json,extension.js} "$EXT_DIR/"

systemctl --user daemon-reload
systemctl --user enable second-screen.service >/dev/null
systemctl --user restart second-screen.service

# A running Wayland session only discovers new extensions at login, so also
# add it to enabled-extensions; it then loads on the next login.
if ! gnome-extensions enable "$UUID" 2>/dev/null; then
    current="$(gsettings get org.gnome.shell enabled-extensions)"
    if [[ "$current" != *"'$UUID'"* ]]; then
        if [[ "$current" == "@as []" || "$current" == "[]" ]]; then
            gsettings set org.gnome.shell enabled-extensions "['$UUID']"
        else
            gsettings set org.gnome.shell enabled-extensions "${current%]}, '$UUID']"
        fi
    fi
    echo "Quick Settings toggle installed; log out and back in once to load it."
fi

systemctl --user --no-pager --lines=0 status second-screen.service | head -3
echo "Installed. Control: Quick Settings > Second Screen, or"
echo "  gdbus call --session -d io.secondscreen.Host -o /io/secondscreen/Host -m io.secondscreen.Host.SetEnabled false"
