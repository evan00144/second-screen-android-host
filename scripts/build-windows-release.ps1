[CmdletBinding()]
param(
    [ValidateSet('Release', 'Debug')]
    [string]$Configuration = 'Release',
    [string]$OutputDirectory,
    [string]$ApkPath,
    [string]$ReleaseRepo = 'evan00144/second-screen-android-host',
    [switch]$SkipDriverBuild,
    [switch]$SkipApk
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$metadata = Get-Content -LiteralPath (Join-Path $root 'version.json') -Raw | ConvertFrom-Json
$version = [string]$metadata.version
$driverVersion = [string]$metadata.driverVersion
$packageName = [string]$metadata.packageName
$androidPackage = [string]$metadata.androidPackage

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $root 'dist'
}
$outputRoot = (New-Item -ItemType Directory -Force -Path $OutputDirectory).FullName

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)] [string]$FilePath,
        [Parameter(Mandatory = $true)] [string[]]$ArgumentList,
        [Parameter(Mandatory = $true)] [string]$Description
    )

    Write-Host "[RUN] $Description" -ForegroundColor Cyan
    & $FilePath @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE."
    }
}

function Resolve-CMake {
    $direct = Get-Command cmake.exe -ErrorAction SilentlyContinue
    if ($null -ne $direct) {
        return $direct.Source
    }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $installPath = (& $vswhere -latest -products * -property installationPath | Select-Object -First 1).Trim()
        if (-not [string]::IsNullOrWhiteSpace($installPath)) {
            $bundled = Join-Path $installPath 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe'
            if (Test-Path -LiteralPath $bundled -PathType Leaf) {
                return $bundled
            }
        }
    }
    throw 'cmake.exe was not found. Install CMake >= 3.20 or the Visual Studio CMake workload.'
}

function Resolve-CTest {
    param([Parameter(Mandatory = $true)] [string]$CMakePath)
    $sibling = Join-Path (Split-Path -Parent $CMakePath) 'ctest.exe'
    if (Test-Path -LiteralPath $sibling -PathType Leaf) {
        return $sibling
    }
    $direct = Get-Command ctest.exe -ErrorAction SilentlyContinue
    if ($null -ne $direct) {
        return $direct.Source
    }
    return $null
}

function Resolve-MSBuild {
    $direct = Get-Command msbuild.exe -ErrorAction SilentlyContinue
    if ($null -ne $direct) {
        return $direct.Source
    }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path -LiteralPath $vswhere -PathType Leaf)) {
        throw 'MSBuild was not found. Install Visual Studio 2022 with C++ and WDK workloads.'
    }
    $resolved = & $vswhere -latest -products * -requires Microsoft.Component.MSBuild -find 'MSBuild\**\Bin\MSBuild.exe' |
        Select-Object -First 1
    if ([string]::IsNullOrWhiteSpace($resolved) -or -not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
        throw 'MSBuild was not found through vswhere.'
    }
    return $resolved.Trim()
}

function Write-Sha256Sums {
    param(
        [Parameter(Mandatory = $true)] [string]$BaseDirectory,
        [Parameter(Mandatory = $true)] [string]$DestinationFile,
        [string[]]$ExcludeNames = @()
    )

    $baseFull = (Resolve-Path -LiteralPath $BaseDirectory).Path
    $files = Get-ChildItem -LiteralPath $baseFull -Recurse -File |
        Where-Object { $ExcludeNames -notcontains $_.Name } |
        Sort-Object FullName

    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($file in $files) {
        $hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $rel = $file.FullName.Substring($baseFull.Length).TrimStart('\', '/').Replace('\', '/')
        $lines.Add("$hash  $rel")
    }
    [System.IO.File]::WriteAllText($DestinationFile, ($lines -join "`n") + "`n", [System.Text.UTF8Encoding]::new($false))
}

Write-Host "Building Extendo Windows release $version ($Configuration x64)" -ForegroundColor White

# 1. Build host & run C++ unit tests
$cmake = Resolve-CMake
$hostBuildDir = Join-Path $root 'build\host'
Invoke-Native $cmake @('-S', (Join-Path $root 'native\streamer'), '-B', $hostBuildDir, '-A', 'x64') 'configure extendo-host'
Invoke-Native $cmake @('--build', $hostBuildDir, '--config', $Configuration) 'build extendo-host'

$hostExe = Join-Path $hostBuildDir 'extendo-host.exe'
if (-not (Test-Path -LiteralPath $hostExe -PathType Leaf)) {
    throw "Host binary not found after build: $hostExe"
}

$ctest = Resolve-CTest -CMakePath $cmake
if ($null -ne $ctest) {
    Invoke-Native $ctest @('--test-dir', $hostBuildDir, '-C', $Configuration, '--output-on-failure') 'run extendo-host unit tests'
}
Write-Host "[PASS] host: $hostExe" -ForegroundColor Green

# 2. Build driver package (unless skipped)
$driverProject = Join-Path $root 'native\driver\iddcx\UsbMonitorIddCx.vcxproj'
$driverPackageDir = Join-Path $root "native\driver\iddcx\x64\$Configuration\UsbMonitorIddCx"
$driverCertPath = Join-Path $root "native\driver\iddcx\x64\$Configuration\UsbMonitorIddCx.cer"
$hasDriverPackage = $false

if (-not $SkipDriverBuild) {
    $msbuild = Resolve-MSBuild
    $driverArgs = @(
        $driverProject,
        '/m',
        "/p:Configuration=$Configuration",
        '/p:Platform=x64'
    )
    $infVerifier = Get-ChildItem -Path (Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin') -Filter 'InfVerif.dll' -Recurse -File -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $infVerifier) {
        Write-Warning 'WDK InfVerif.dll is missing; skipping package verification. Inf2Cat and test-signing still run.'
        $driverArgs += '/p:SkipPackageVerification=true'
    }
    Invoke-Native $msbuild $driverArgs 'build IddCx driver'
}

$requiredDriverFiles = @(
    (Join-Path $driverPackageDir 'UsbMonitorIddCx.inf'),
    (Join-Path $driverPackageDir 'UsbMonitorIddCx.dll'),
    (Join-Path $driverPackageDir 'usbmonitoriddcx.cat')
)
$missingDriverFiles = @($requiredDriverFiles | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) })
if ($missingDriverFiles.Count -eq 0) {
    $infContent = Get-Content -LiteralPath (Join-Path $driverPackageDir 'UsbMonitorIddCx.inf') -Raw
    if ($infContent -notmatch ('DriverVer=.*,' + [regex]::Escape($driverVersion))) {
        throw "Driver INF version does not match version.json driverVersion ($driverVersion)."
    }
    $hasDriverPackage = $true
    Write-Host "[PASS] driver package ($driverVersion): $driverPackageDir" -ForegroundColor Green
}
elseif (-not $SkipDriverBuild) {
    throw "Driver package is incomplete after build: $($missingDriverFiles -join ', ')"
}
else {
    Write-Warning 'Driver package not included (-SkipDriverBuild and no prebuilt package found).'
}

# 3. Resolve & verify signed Android APK
$apkFileName = "$packageName-$version.apk"
$resolvedApk = $null
if (-not $SkipApk) {
    if (-not [string]::IsNullOrWhiteSpace($ApkPath)) {
        if (-not (Test-Path -LiteralPath $ApkPath -PathType Leaf)) {
            throw "Specified APK not found: $ApkPath"
        }
        $resolvedApk = (Resolve-Path -LiteralPath $ApkPath).Path
    }
    else {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $cachedApk = Join-Path $outputRoot $apkFileName
        $cachedSums = Join-Path $outputRoot "SHA256SUMS.v$version"
        $baseUrl = "https://github.com/$ReleaseRepo/releases/download/v$version"

        if (-not (Test-Path -LiteralPath $cachedSums -PathType Leaf)) {
            Write-Host "[RUN] download release SHA256SUMS (v$version)" -ForegroundColor Cyan
            Invoke-WebRequest -Uri "$baseUrl/SHA256SUMS" -OutFile $cachedSums -UseBasicParsing
        }
        if (-not (Test-Path -LiteralPath $cachedApk -PathType Leaf)) {
            Write-Host "[RUN] download signed APK ($apkFileName)" -ForegroundColor Cyan
            Invoke-WebRequest -Uri "$baseUrl/$apkFileName" -OutFile $cachedApk -UseBasicParsing
        }

        $sumLines = Get-Content -LiteralPath $cachedSums
        $expectedLine = $sumLines | Where-Object { $_ -match ("\s+" + [regex]::Escape($apkFileName) + "$") } | Select-Object -First 1
        if ([string]::IsNullOrWhiteSpace($expectedLine)) {
            throw "Could not find $apkFileName entry in downloaded SHA256SUMS."
        }
        $expectedHash = ($expectedLine -split '\s+')[0].Trim().ToLowerInvariant()
        $actualHash = (Get-FileHash -LiteralPath $cachedApk -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne $expectedHash) {
            throw "APK SHA-256 mismatch! expected=$expectedHash actual=$actualHash"
        }
        Write-Host "[PASS] APK verified (SHA-256 $actualHash): $cachedApk" -ForegroundColor Green
        $resolvedApk = $cachedApk
    }
}

# 4. Assemble staging directory
$bundleName = "$packageName-windows-$version-x64"
$stagingDir = Join-Path $outputRoot "staging\$bundleName"
if (Test-Path -LiteralPath $stagingDir) {
    Remove-Item -LiteralPath $stagingDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $stagingDir | Out-Null

Copy-Item -LiteralPath $hostExe -Destination (Join-Path $stagingDir 'extendo-host.exe') -Force
Copy-Item -LiteralPath (Join-Path $root 'version.json') -Destination (Join-Path $stagingDir 'version.json') -Force

if ($hasDriverPackage) {
    $driverDest = Join-Path $stagingDir 'driver'
    New-Item -ItemType Directory -Force -Path $driverDest | Out-Null
    foreach ($file in $requiredDriverFiles) {
        Copy-Item -LiteralPath $file -Destination $driverDest -Force
    }
    if (Test-Path -LiteralPath $driverCertPath -PathType Leaf) {
        Copy-Item -LiteralPath $driverCertPath -Destination $driverDest -Force
    }
}

$scriptsDest = Join-Path $stagingDir 'scripts'
New-Item -ItemType Directory -Force -Path $scriptsDest | Out-Null
foreach ($scriptName in @('install-driver.ps1', 'install-driver-one-boot.ps1', 'windows-check.ps1')) {
    Copy-Item -LiteralPath (Join-Path $root "scripts\$scriptName") -Destination $scriptsDest -Force
}

if ($null -ne $resolvedApk) {
    Copy-Item -LiteralPath $resolvedApk -Destination (Join-Path $stagingDir $apkFileName) -Force
}

$readmeText = @"
Extendo Windows Host $version (Developer / Test-Signing Release)
================================================================

Contents
--------
- extendo-host.exe             Windows H.264 streamer host (NVENC / Media Foundation fallback,
                               automatic ADB device detection + reverse + app launch, system tray mode)
- driver\                      IddCx virtual display driver package ($driverVersion, test-signed)
- scripts\                     Driver installer and health-check scripts
- $apkFileName                 Signed Android app ($androidPackage)
- SHA256SUMS                   SHA-256 checksums for all files in this bundle

Requirements
------------
- Windows 10 / 11 (x64)
- Administrator PowerShell (required for driver installation and global FrameRing access)
- Android SDK Platform Tools (adb.exe on PATH or in %LOCALAPPDATA%\Android\Sdk\platform-tools)
- Windows WDK devgen.exe only needed once to create the virtual display root device
- An Android 10+ device with USB debugging enabled

Step 1: Install the Virtual Display Driver (Test-Signing / Developer Mode)
--------------------------------------------------------------------------
Option A - Persistent test-signing (requires Secure Boot disabled in UEFI):
  1. Open an Administrator PowerShell in this extracted folder.
  2. Enable test-signing and reboot:
       .\scripts\install-driver.ps1 -DriverPackagePath .\driver -EnableTestSigning
  3. After reboot, install and trust the test certificate:
       .\scripts\install-driver.ps1 -DriverPackagePath .\driver -TrustTestCertificate

Option B - One-boot mode (keeps Secure Boot enabled; lasts until next reboot):
  1. Boot via Advanced startup -> Startup Settings -> Restart -> press 7 / F7
     ("Disable driver signature enforcement").
  2. Open an Administrator PowerShell in this extracted folder and run:
       .\scripts\install-driver-one-boot.ps1 -DriverPackagePath .\driver

Step 2: Install the Android App
-------------------------------
Connect your Android device over USB (enable USB debugging), then run:
  adb install -r .\$apkFileName

Note: If you previously installed a debug build of $androidPackage, uninstall it first
because debug and release builds use different signing keys.

Step 3: Run Extendo Host
------------------------
From an Administrator PowerShell:

  Tray mode (recommended; icon in notification area with status, On/Off toggle, Exit):
    .\extendo-host.exe --tray --width 1920 --height 1200 --fps 60 --bitrate 8000000

  Console mode:
    .\extendo-host.exe --width 1920 --height 1200 --fps 60 --bitrate 8000000

  Check encoder without starting a session:
    .\extendo-host.exe --probe-encoder --width 1920 --height 1200 --fps 60 --bitrate 8000000

By default, extendo-host automatically detects your Android device via `adb track-devices`,
sets up `adb reverse tcp:5000 tcp:5000`, checks the installed Android app version, and opens
Extendo on the device. Pass --no-auto-launch to keep manual app launch, or --no-adb to manage
adb reverse manually.

Logs in tray mode are written to: %LOCALAPPDATA%\Extendo\extendo-host.log
(Right-click the tray icon -> "Open log file".)

Verify Checksums
----------------
From PowerShell inside this folder:
  Get-Content .\SHA256SUMS | ForEach-Object {
    `$parts = `$_ -split '\s+', 2
    `$actual = (Get-FileHash `$parts[1] -Algorithm SHA256).Hash.ToLower()
    if (`$actual -ne `$parts[0]) { throw "Mismatch: `$(`$parts[1])" }
  }; 'OK'
"@
[System.IO.File]::WriteAllText((Join-Path $stagingDir 'README-INSTALL.txt'), $readmeText, [System.Text.UTF8Encoding]::new($false))

# Checksums inside the zip
Write-Sha256Sums -BaseDirectory $stagingDir -DestinationFile (Join-Path $stagingDir 'SHA256SUMS') -ExcludeNames @('SHA256SUMS')

# 5. Create zip archive and outer SHA256SUMS
$zipPath = Join-Path $outputRoot "$bundleName.zip"
if (Test-Path -LiteralPath $zipPath) {
    Remove-Item -LiteralPath $zipPath -Force
}
Compress-Archive -Path (Join-Path $stagingDir '*') -DestinationPath $zipPath -CompressionLevel Optimal

$outerSumFile = Join-Path $outputRoot "$bundleName.zip.sha256"
$zipHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText($outerSumFile, "$zipHash  $bundleName.zip`n", [System.Text.UTF8Encoding]::new($false))

Write-Host "[PASS] release archive: $zipPath" -ForegroundColor Green
Write-Host "[PASS] archive SHA-256: $zipHash" -ForegroundColor Green
Write-Host "[PASS] checksum file:   $outerSumFile" -ForegroundColor Green
