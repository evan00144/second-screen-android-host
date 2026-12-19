#!/usr/bin/env bash
# Development install of the Extendo Linux host, run straight from this checkout:
# a systemd user service (extendo.service) with D-Bus activation, the GNOME
# Quick Settings extension, and the `extendo-host` / `extendo` launchers in
# ~/.local/bin.
#
#   scripts/linux/install.sh           install or update (idempotent; re-run after moving the repo)
#   scripts/linux/install.sh --check   preflight only: report what would change, change nothing
#   scripts/linux/install.sh --remove  uninstall (settings in ~/.config/extendo are kept)
#
# Dev installs made before the rename ("Second Screen": second-screen.service,
# io.secondscreen.Host, second-screen@secondscreen.io) are retired on install
# and on --remove: the old service is stopped and disabled, and its files are
# moved - never deleted - to ~/.local/share/extendo/legacy-backup/<time>/.
# ~/.config/second-screen is left untouched; the host imports it once.
set -euo pipefail

MODE=install
case "${1:-}" in
    "") ;;
    --check) MODE=check ;;
    --remove) MODE=remove ;;
    -h | --help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
esac

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST_DIR="$REPO/hosts/linux"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_DIR="$HOME/.local/bin"
UNIT_DIR="$CONFIG_HOME/systemd/user"
PORT=5000
MARKER="# Installed by Extendo scripts/linux/install.sh"

UUID="extendo@evan00144.github.io"
BUS="io.github.evan00144.Extendo"
UNIT_NAME="extendo.service"
UNIT="$UNIT_DIR/$UNIT_NAME"
DBUS_FILE="$DATA_HOME/dbus-1/services/$BUS.service"
EXT_SRC="$HOST_DIR/gnome-extension/$UUID"
EXT_DIR="$DATA_HOME/gnome-shell/extensions/$UUID"
LAUNCHERS=("$BIN_DIR/extendo-host" "$BIN_DIR/extendo")

LEGACY_UNIT_NAME="second-screen.service"
LEGACY_UNIT="$UNIT_DIR/$LEGACY_UNIT_NAME"
LEGACY_DBUS="$DATA_HOME/dbus-1/services/io.secondscreen.Host.service"
LEGACY_UUID="second-screen@secondscreen.io"
LEGACY_EXT="$DATA_HOME/gnome-shell/extensions/$LEGACY_UUID"
LEGACY_CONFIG="$CONFIG_HOME/second-screen/config.json"

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# True when $1 is a file this project wrote (contains the fixed string $2).
owned() { [[ -f "$1" ]] && grep -qF -- "$2" "$1"; }
# True when $1 does not exist or was written by this script.
ours_or_absent() { [[ ! -e "$1" ]] || owned "$1" "$MARKER"; }
ext_ours() { owned "$1/metadata.json" "\"$2\""; }

# Add or remove a UUID in org.gnome.shell enabled-extensions, keeping the rest.
edit_enabled() {
    command -v gsettings >/dev/null || return 0
    gsettings get org.gnome.shell enabled-extensions >/dev/null 2>&1 || return 0
    python3 - "$1" "$2" <<'PY'
import sys
from gi.repository import Gio
action, uuid = sys.argv[1:]
settings = Gio.Settings.new("org.gnome.shell")
current = settings.get_strv("enabled-extensions")
if action == "add":
    wanted = current if uuid in current else current + [uuid]
else:
    wanted = [u for u in current if u != uuid]
if wanted != current:
    settings.set_strv("enabled-extensions", wanted)
    Gio.Settings.sync()
PY
}

legacy_items=()
detect_legacy() {
    legacy_items=()
    if owned "$LEGACY_UNIT" "secondscreen"; then legacy_items+=("$LEGACY_UNIT")
    elif [[ -e "$LEGACY_UNIT" ]]; then warn "$LEGACY_UNIT was not written by this project; leaving it alone"; fi
    if owned "$LEGACY_DBUS" "Name=io.secondscreen.Host"; then legacy_items+=("$LEGACY_DBUS")
    elif [[ -e "$LEGACY_DBUS" ]]; then warn "$LEGACY_DBUS was not written by this project; leaving it alone"; fi
    if ext_ours "$LEGACY_EXT" "$LEGACY_UUID"; then legacy_items+=("$LEGACY_EXT")
    elif [[ -e "$LEGACY_EXT" ]]; then warn "$LEGACY_EXT does not look like ours; leaving it alone"; fi
}

retire_legacy() {
    detect_legacy
    ((${#legacy_items[@]})) || return 0
    local backup
    backup="$DATA_HOME/extendo/legacy-backup/$(date +%Y%m%d-%H%M%S)"
    say "Retiring the pre-rename Second Screen dev install (backup: $backup)"
    mkdir -p "$backup"
    if [[ " ${legacy_items[*]} " == *" $LEGACY_UNIT "* ]]; then
        systemctl --user disable --now "$LEGACY_UNIT_NAME" >/dev/null 2>&1 || true
    fi
    gnome-extensions disable "$LEGACY_UUID" 2>/dev/null || true
    edit_enabled remove "$LEGACY_UUID"
    for item in "${legacy_items[@]}"; do
        mv -- "$item" "$backup/"
        say "  moved $item"
    done
    # Normally removed by `disable`; also covers a session without a user bus.
    local wants="$UNIT_DIR/graphical-session.target.wants/$LEGACY_UNIT_NAME"
    if [[ -L "$wants" && "$(readlink "$wants")" == *"$LEGACY_UNIT_NAME" ]]; then
        mv -- "$wants" "$backup/$LEGACY_UNIT_NAME.wants-link"
        say "  moved $wants"
    fi
    if [[ -f "$LEGACY_CONFIG" ]]; then
        cp -p -- "$LEGACY_CONFIG" "$backup/config.json"
        say "  copied $LEGACY_CONFIG (original kept in place)"
    fi
    systemctl --user daemon-reload
}

preflight() {
    local failed=0 dir
    say "Preflight"
    for cmd in python3 systemctl adb gnome-extensions; do
        if command -v "$cmd" >/dev/null; then say "  ok      $cmd"
        else say "  missing $cmd"; [[ $cmd == adb ]] || failed=1; fi
    done
    for dir in /etc/systemd/user /usr/lib/systemd/user /usr/local/lib/systemd/user; do
        if [[ -e "$dir/$UNIT_NAME" ]]; then
            say "  conflict: a packaged $UNIT_NAME exists in $dir; a user unit in $UNIT_DIR would"
            say "            shadow it. Use the package instead of this dev install."
            failed=1
        fi
    done
    for path in "$UNIT" "$DBUS_FILE" "${LAUNCHERS[@]}"; do
        if ! ours_or_absent "$path"; then
            say "  conflict: $path exists and was not written by this script"
            failed=1
        fi
    done
    if [[ -e "$EXT_DIR" ]] && ! ext_ours "$EXT_DIR" "$UUID"; then
        say "  conflict: $EXT_DIR exists and is not this extension"
        failed=1
    fi
    detect_legacy
    if ((${#legacy_items[@]})); then
        say "  legacy Second Screen install found; it will be stopped and moved to a backup:"
        printf '            %s\n' "${legacy_items[@]}"
    fi
    [[ -f "$LEGACY_CONFIG" ]] && say "  legacy settings $LEGACY_CONFIG will be imported once (kept in place)"
    if command -v ss >/dev/null && [[ -n "$(ss -ltnH "sport = :$PORT" 2>/dev/null)" ]]; then
        if ! systemctl --user -q is-active "$UNIT_NAME" "$LEGACY_UNIT_NAME" 2>/dev/null; then
            warn "TCP port $PORT is already in use by another process; the host will not start until it is free:"
            ss -ltnpH "sport = :$PORT" >&2 || true
        fi
    fi
    if ! PYTHONPATH="$HOST_DIR" python3 -m extendo --check; then
        say "  host prerequisite check failed (see above)"
        failed=1
    fi
    return $failed
}

write_launcher() { # path module
    cat >"$1" <<EOF
#!/bin/sh
$MARKER
export PYTHONPATH="$HOST_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
exec /usr/bin/python3 -m $2 "\$@"
EOF
    chmod 755 "$1"
}

install_files() {
    mkdir -p "$UNIT_DIR" "$(dirname "$DBUS_FILE")" "$BIN_DIR" "$(dirname "$EXT_DIR")"
    write_launcher "$BIN_DIR/extendo-host" extendo
    write_launcher "$BIN_DIR/extendo" extendo.cli

    cat >"$UNIT" <<EOF
$MARKER
[Unit]
Description=Extendo host (Android device as a second display)
Documentation=file://$HOST_DIR/README.md
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=dbus
BusName=$BUS
ExecStart=$BIN_DIR/extendo-host
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF

    cat >"$DBUS_FILE" <<EOF
$MARKER
[D-BUS Service]
Name=$BUS
Exec=/bin/false
SystemdService=$UNIT_NAME
EOF

    rm -rf -- "$EXT_DIR"
    cp -r -- "$EXT_SRC" "$EXT_DIR"
}

remove_files() {
    systemctl --user disable --now "$UNIT_NAME" >/dev/null 2>&1 || true
    gnome-extensions disable "$UUID" 2>/dev/null || true
    edit_enabled remove "$UUID"
    for path in "$UNIT" "$DBUS_FILE" "${LAUNCHERS[@]}"; do
        if owned "$path" "$MARKER"; then rm -f -- "$path"; say "  removed $path"; fi
    done
    if ext_ours "$EXT_DIR" "$UUID"; then rm -rf -- "$EXT_DIR"; say "  removed $EXT_DIR"; fi
    systemctl --user daemon-reload
}

case "$MODE" in
check)
    if preflight; then say "Preflight passed; nothing was changed."; else exit 1; fi
    ;;
remove)
    say "Removing the Extendo dev install"
    remove_files
    retire_legacy
    say "Removed. Settings are kept in $CONFIG_HOME/extendo/."
    ;;
install)
    preflight || die "preflight failed; nothing was changed"
    retire_legacy
    install_files
    systemctl --user daemon-reload
    systemctl --user enable "$UNIT_NAME" >/dev/null
    systemctl --user restart "$UNIT_NAME"
    # A running Wayland session only discovers new extensions at login, so also
    # add it to enabled-extensions; it then loads on the next login.
    if ! gnome-extensions enable "$UUID" 2>/dev/null; then
        edit_enabled add "$UUID"
        say "Quick Settings toggle installed; log out and back in once to load it."
    fi
    systemctl --user --no-pager --lines=0 status "$UNIT_NAME" | head -3 || true
    say "Installed. Control: Quick Settings > Extendo, or \`extendo status|on|off\`."
    [[ ":$PATH:" == *":$BIN_DIR:"* ]] || say "Note: $BIN_DIR is not on PATH; run $BIN_DIR/extendo."
    ;;
esac
