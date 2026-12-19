#!/usr/bin/env bash
# Build the Extendo Android app and optionally install it on the connected device.
#   scripts/linux/build-android.sh [--install]
# Uses ANDROID_HOME (default ~/Android/Sdk) and gradle from PATH or ~/.local/opt/gradle-8.9.
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"
gradle_bin="$(command -v gradle || echo "$HOME/.local/opt/gradle-8.9/bin/gradle")"
command -v java >/dev/null || { echo "JDK 17+ missing: sudo apt install openjdk-17-jdk-headless" >&2; exit 1; }
[ -x "$gradle_bin" ] || { echo "Gradle 8.7+ not found" >&2; exit 1; }
[ -d "$ANDROID_HOME/platforms/android-35" ] || {
  echo "Android SDK platform 35 missing; install with:" >&2
  echo "  $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager 'platforms;android-35' 'build-tools;34.0.0'" >&2
  exit 1; }
"$gradle_bin" -p "$repo/apps/android" --no-daemon -q :app:assembleDebug
version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$repo/version.json")"
package="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["androidPackage"])' "$repo/version.json")"
apk="$repo/apps/android/app/build/outputs/apk/debug/extendo-$version-debug.apk"
echo "built $apk"
if [ "${1:-}" = "--install" ]; then
  adb install -r "$apk"
  adb shell am start -n "$package/.MainActivity"
fi
