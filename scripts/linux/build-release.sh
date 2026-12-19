#!/usr/bin/env bash
# Build signed release artifacts into dist/:
#   extendo-<version>.apk, extendo_<version>_all.deb (bundles the APK), SHA256SUMS
#
# Signing key (never stored in the repository):
#   EXTENDO_KEYSTORE                default ~/.local/share/extendo-signing/extendo-release.jks
#   EXTENDO_KEYSTORE_PASSWORD_FILE  default ~/.local/share/extendo-signing/keystore.pass
#   EXTENDO_KEY_ALIAS               default extendo
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
signing="$HOME/.local/share/extendo-signing"
export EXTENDO_KEYSTORE="${EXTENDO_KEYSTORE:-$signing/extendo-release.jks}"
export EXTENDO_KEYSTORE_PASSWORD_FILE="${EXTENDO_KEYSTORE_PASSWORD_FILE:-$signing/keystore.pass}"
export EXTENDO_KEY_ALIAS="${EXTENDO_KEY_ALIAS:-extendo}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"
for f in "$EXTENDO_KEYSTORE" "$EXTENDO_KEYSTORE_PASSWORD_FILE"; do
  [ -f "$f" ] || { echo "missing signing file: $f" >&2; exit 1; }
done
gradle_bin="$(command -v gradle || echo "$HOME/.local/opt/gradle-8.9/bin/gradle")"
apksigner="$(ls -d "$ANDROID_HOME"/build-tools/*/apksigner 2>/dev/null | sort -V | tail -1)"
[ -x "$apksigner" ] || { echo "apksigner not found under $ANDROID_HOME/build-tools" >&2; exit 1; }
version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$repo/version.json")"
dist="$repo/dist"

echo "== tests"
python3 -m unittest discover -s "$repo/hosts/linux/tests" 2>&1 | tail -1

echo "== Android release $version"
"$gradle_bin" -p "$repo/apps/android" --no-daemon -q clean :app:assembleRelease
apk="$repo/apps/android/app/build/outputs/apk/release/extendo-$version.apk"
"$apksigner" verify --print-certs "$apk" | grep -E "Signer #1 certificate (DN|SHA-256)"

echo "== Debian package"
rm -rf -- "$dist"; mkdir -p "$dist"
install -m 644 "$apk" "$dist/extendo-$version.apk"
"$repo/scripts/linux/build-deb.sh" --apk "$apk" --out "$dist"

(cd "$dist" && sha256sum -- * >SHA256SUMS && cat SHA256SUMS)
