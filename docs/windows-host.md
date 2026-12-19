# Windows host

The original Extendo host: a Windows IddCx indirect display driver plus a native
streamer (`extendo-host.exe`) that serves the same SSV1 protocol to the same Android app
(`io.github.evan00144.extendo`). It is developed alongside the Linux host in this
repository, and it must be built and tested on Windows.

Retained Windows identifiers: the driver keeps its `UsbMonitor*` names (hardware ID
`Root\UsbMonitorTransportIddCx`, shared objects `Global\UsbMonitorTransport.*`) because
an installed driver and a running host find each other through them; renaming them needs
a coordinated driver reinstall that has not been done or tested.

## Status

Windows host `0.22.0` (`windows-0.22`, developer / test-signing release):

- Host metadata unified with [version.json](../version.json) (`0.22.0`, `versionCode 22`,
  `driverVersion 1.18.0.0`, `androidPackage io.github.evan00144.extendo`), including
  embedded Windows `VERSIONINFO` and Extendo app icon.
- Socket send buffer (`SO_SNDBUF`) increased from 32 KiB to **256 KiB** so a full H.264
  IDR keyframe (~100+ KB) fits without blocking `send()` across ADB round trips
  (matching the Linux host).
- Event-driven ADB integration (`adb track-devices`, ported from
  [hosts/linux/extendo/adb.py](../hosts/linux/extendo/adb.py)): automatic device
  detection, automatic `adb reverse tcp:<port> tcp:<port>` on connect/reconnect,
  automatic Android app launch (`io.github.evan00144.extendo/.MainActivity`), and
  installed app version check.
- System tray mode (`--tray`): notification area icon with live status tooltip, On/Off
  streaming toggle, Auto-launch toggle, opt-in Windows login autostart (`HKCU\...\Run`),
  log file shortcut (`%LOCALAPPDATA%\Extendo\extendo-host.log`), and clean Exit.
- Last measured end-to-end streaming baseline: Phase 21 (`0.21.0`, driver `1.18.0.0`) at
  1920x1200 60 FPS, 8 Mbps H.264, NVIDIA NVENC on RTX 2050, Xiaomi 25099RP13G Android
  client. End-to-end runtime validation of Windows host `0.22.0` with the signed `0.22.0`
  Android APK is pending hardware testing with the driver enabled.

The current transport uses `adb reverse`. Native USB transport and Android touch injection
remain future work.

## Components

- `native/driver/iddcx`: Windows IddCx virtual display driver and FrameRing producer.
- `native/streamer`: FrameRing reader, H.264 encoder (NVENC / Media Foundation fallback),
  TCP SSV1 host, `AdbWatcher`, `TrayApp`, and C++ unit tests (`extendo-host-tests`).
- `apps/android`: Android TCP receiver and `MediaCodec` renderer.
- `scripts`: Driver installation, build, diagnostics, and Windows release packaging helpers.
- `prd.md`: Product vision and original architecture.
- `docs/interaction-latency-spec.md`: Latency objective and acceptance criteria.
- `docs/implementation-plan.md`: Ordered implementation plan.
- `docs/latency-test-plan.md`: Repeatable 30/60 FPS latency test procedure.

## Requirements

- Windows 10 or Windows 11 (x64)
- Administrator PowerShell for driver installation and host execution
  (`SeCreateGlobalPrivilege` for `Global\UsbMonitorTransport.*`)
- Visual Studio 2022 (C++ desktop workload), Windows SDK, and WDK (for driver builds and
  `devgen.exe`)
- CMake 3.20 or newer (or CMake bundled with Visual Studio 2022)
- Android SDK Platform Tools (`adb`)
- JDK 17 or newer and Gradle 8.9 (only if building the Android APK locally)

## Build

Host + unit tests:

```powershell
cmake -S .\native\streamer -B .\build\host -A x64
cmake --build .\build\host --config Release
ctest --test-dir .\build\host -C Release --output-on-failure
```

Full Windows release zip (`dist\extendo-windows-0.22.0-x64.zip` with host, driver package,
verified signed APK from GitHub release `v0.22.0`, install scripts, `README-INSTALL.txt`,
and `SHA256SUMS`):

```powershell
.\scripts\build-windows-release.ps1
```

Skip the WDK driver build (host-only bundle) or supply a local APK:

```powershell
.\scripts\build-windows-release.ps1 -SkipDriverBuild -ApkPath .\path\to\extendo-0.22.0.apk
```

Developer build/install workflow (renamed from `phase16-*`):

```powershell
.\scripts\windows-build.ps1                                # host + driver
.\scripts\windows-build.ps1 -InstallDriver -VerifyRuntime  # persistent test-signing
.\scripts\windows-build.ps1 -Target Windows -InstallDriver -OneBoot  # Secure Boot one-boot mode
.\scripts\windows-check.ps1 -RequireHost -RequireAndroid
.\scripts\windows-diagnostics.ps1
```

Driver installation details remain in [scripts/install-driver.ps1](../scripts/install-driver.ps1)
and [scripts/install-driver-one-boot.ps1](../scripts/install-driver-one-boot.ps1).

Windows and Android are separate install targets. Stop any running host before replacing
binaries; the host rejects concurrent FrameRing owners.

## Run

Install the signed Android release APK (uninstall any prior debug build first because
debug and release signing keys differ):

```powershell
adb install -r .\dist\extendo-0.22.0.apk
```

From an Administrator PowerShell:

```powershell
# System tray mode (auto ADB reverse + auto-launch + tray status/On-Off/Exit)
.\build\host\extendo-host.exe --tray --width 1920 --height 1200 --fps 60 --bitrate 8000000

# Console mode (auto ADB reverse + auto-launch enabled by default)
.\build\host\extendo-host.exe --width 1920 --height 1200 --fps 60 --bitrate 8000000
```

Useful options:

- `--tray`: run with a notification area icon and copy logs to `%LOCALAPPDATA%\Extendo\extendo-host.log`.
- `--no-auto-launch`: keep automatic `adb reverse`, but do not open the Android app automatically.
- `--no-adb`: disable automatic ADB watcher and manage `adb reverse tcp:5000 tcp:5000` manually.
- `--serial <id>`: watch only a specific ADB device serial.
- `--adb <path>`: explicit path to `adb.exe`.
- `--log-file <path>`: copy stdout/stderr to a log file.
- `--autostart on|off`: explicitly configure the current user's Windows `Run` key for `--tray` mode.
- `--probe-encoder`: verify NVENC / Media Foundation encoder initialization without opening the driver.
- `--version`: print version metadata from `version.json` and exit.

These IPC messages are expected when the driver still owns the shared objects from a
previous host run:

```text
[IPC] reusing existing FrameRing mapping; resetting shared state
[IPC] reusing existing FrameReady event; cleared stale signal
```

Restart the PnP device only when the driver itself must be reset; it is no longer required
for normal host restarts.

## Current Reliability Rules

- Host sends heartbeat packets while the captured image is unchanged.
- Host sends cursor position sideband packets; Android renders a low-latency cursor overlay.
- Android does not treat a static desktop as a dead connection.
- Socket send buffer is 256 KiB so full IDR keyframes do not stall `send()` over ADB.
- NVENC emits IDR plus SPS/PPS every quarter second.
- Socket writes fail within two seconds when the client stops reading.
- Unplugging the USB device disconnects the active client socket immediately via `adb track-devices`.
