# Migrating from "Second Screen" to Extendo

Development builds made before the rename used different identifiers. They can run side by
side with Extendo only in theory: both hosts listen on TCP port 5000 and manage the same
`adb reverse` rule, so exactly one may run. The installer retires the old one.

| | Before | Extendo |
| --- | --- | --- |
| Python package / command | `secondscreen`, `python3 -m secondscreen` | `extendo`, `extendo-host` (daemon), `extendo` (CLI) |
| systemd user unit | `second-screen.service` | `extendo.service` |
| D-Bus name and path | `io.secondscreen.Host`, `/io/secondscreen/Host` | `io.github.evan00144.Extendo`, `/io/github/evan00144/Extendo` |
| D-Bus activation file | `~/.local/share/dbus-1/services/io.secondscreen.Host.service` | `~/.local/share/dbus-1/services/io.github.evan00144.Extendo.service` |
| GNOME extension | `second-screen@secondscreen.io` | `extendo@evan00144.github.io` |
| Settings | `~/.config/second-screen/config.json` | `~/.config/extendo/config.json` |
| Android app | `com.secondscreen.android` ("Second Screen") | `io.github.evan00144.extendo` ("Extendo") |
| Installer | `scripts/linux/install-host.sh` | `scripts/linux/install.sh` |

The streaming protocol (SSV1) did not change.

## Important: the old service stops working after updating the checkout

The old unit runs `python3 -m secondscreen` from this checkout. Once the checkout contains
the rename, that module no longer exists: an old service that is already running keeps
running, but it fails the next time it starts (next login, or a restart). Run the installer
right after updating.

## Steps

1. Preview what will change (nothing is modified):

   ```bash
   scripts/linux/install.sh --check
   ```

2. Install Extendo. The installer finds the old install and, only for files it can identify
   as written by this project:
   - stops and disables `second-screen.service` and disables the old extension;
   - **moves** (never deletes) the old unit, its `graphical-session.target.wants` link, the
     D-Bus activation file and the extension directory to
     `~/.local/share/extendo/legacy-backup/<date-time>/`, plus a copy of the old settings;
   - then installs and starts `extendo.service`.

   ```bash
   scripts/linux/install.sh
   ```

   It refuses to overwrite files it did not write, and refuses to install when a packaged
   `extendo.service` exists in `/usr/lib/systemd/user` or `/etc/systemd/user` (a user unit
   would shadow the packaged one).

3. Log out and back in so GNOME Shell loads the new extension.

4. Install the new Android app with the device plugged in:

   ```bash
   scripts/linux/build-android.sh --install
   ```

   The old **Second Screen** app is a different application ID, so it is not replaced and its
   data is not touched. Extendo only opens the new app. Remove the old one yourself when you
   no longer need it: `adb uninstall com.secondscreen.android`, or uninstall it on the device.

5. Check:

   ```bash
   extendo status
   systemctl --user status extendo
   gnome-extensions info extendo@evan00144.github.io
   ```

Settings (on/off, auto-launch, saved monitor arrangements) are imported once from
`~/.config/second-screen/config.json` when `~/.config/extendo/config.json` does not exist.
The old file is left in place.

## Rollback

1. Remove Extendo (settings in `~/.config/extendo/` are kept):

   ```bash
   scripts/linux/install.sh --remove
   ```

2. Reinstall the old host from the last pre-rename commit. The backed-up files point at
   `python3 -m secondscreen` in the checkout, so they only work with a pre-rename checkout:

   ```bash
   git switch --detach 92470a8
   scripts/linux/install-host.sh
   ```

   The old Android app is still installed unless you removed it.

## Optional cleanup

After you are satisfied with Extendo, you can delete what the migration kept:

```bash
rm -r ~/.local/share/extendo/legacy-backup ~/.config/second-screen
```
