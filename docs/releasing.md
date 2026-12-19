# Releasing Extendo

## Signing key

Release APKs are signed with a dedicated key that is **not** stored in this repository:

| File | Default location |
| --- | --- |
| Keystore (PKCS12, alias `extendo`, RSA 4096) | `~/.local/share/extendo-signing/extendo-release.jks` |
| Keystore and key password | `~/.local/share/extendo-signing/keystore.pass` |

Certificate SHA-256: `d7cb3b9378d7f5209db02d17b86601aa7d86fdda3614844e854d101439757c15`

**Back both files up somewhere safe and offline.** Android only installs an update over an
existing app when it is signed with the same key; if the key is lost, every user has to
uninstall the app before they can install a new release.

Other locations can be used through `EXTENDO_KEYSTORE`, `EXTENDO_KEYSTORE_PASSWORD_FILE` and
`EXTENDO_KEY_ALIAS`. Without them, `assembleRelease` produces an unsigned APK.

## Steps

1. Bump `version` and `versionCode` in [version.json](../version.json) and `__version__` in
   `hosts/linux/extendo/__init__.py` (the tests and `build-deb.sh` check they agree).
2. Add the release to [CHANGELOG.md](../CHANGELOG.md).
3. Build and check the artifacts:

   ```bash
   scripts/linux/build-release.sh
   ```

   This runs the unit tests, builds and verifies the signed APK, and writes `dist/`:
   `extendo-<version>.apk`, `extendo_<version>_all.deb` (with the APK bundled as
   `/usr/share/extendo/extendo.apk`) and `SHA256SUMS`.
4. Commit, tag and publish:

   ```bash
   git tag -a v<version> -m "Extendo <version>"
   git push origin main v<version>
   gh release create v<version> dist/* --title "Extendo <version>" --notes-file <notes>
   ```

## Package layout

| Path | Contents |
| --- | --- |
| `/usr/lib/extendo/extendo/` | Python host package |
| `/usr/bin/extendo-host`, `/usr/bin/extendo` | daemon and CLI launchers |
| `/usr/lib/systemd/user/extendo.service` | user service, enabled globally on first install |
| `/usr/share/dbus-1/services/io.github.evan00144.Extendo.service` | D-Bus activation |
| `/usr/share/gnome-shell/extensions/extendo@evan00144.github.io/` | Quick Settings extension |
| `/usr/share/extendo/extendo.apk` | Android app |
