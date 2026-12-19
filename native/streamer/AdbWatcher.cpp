#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include "AdbWatcher.h"

#include <windows.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstdlib>
#include <iostream>
#include <sstream>

namespace extendo {
namespace {

constexpr std::array<uint32_t, 4> kRestartBackoffMs = {500, 1000, 2000, 5000};

std::string TrimWhitespace(std::string_view input) {
    size_t start = 0;
    while (start < input.size() &&
           (input[start] == ' ' || input[start] == '\t' || input[start] == '\r' || input[start] == '\n')) {
        ++start;
    }
    size_t end = input.size();
    while (end > start &&
           (input[end - 1] == ' ' || input[end - 1] == '\t' || input[end - 1] == '\r' || input[end - 1] == '\n')) {
        --end;
    }
    return std::string(input.substr(start, end - start));
}

bool FileExists(const std::string& path) {
    if (path.empty()) {
        return false;
    }
    const DWORD attrs = GetFileAttributesA(path.c_str());
    return attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0;
}

std::string GetEnvString(const char* name) {
    char buffer[32768]{};
    const DWORD len = GetEnvironmentVariableA(name, buffer, static_cast<DWORD>(sizeof(buffer)));
    if (len == 0 || len >= sizeof(buffer)) {
        return {};
    }
    return std::string(buffer, len);
}

bool ReadExactFromPipe(HANDLE pipe, char* destination, size_t count, const std::atomic_bool& stopFlag) {
    size_t offset = 0;
    while (offset < count && !stopFlag.load()) {
        DWORD bytesRead = 0;
        const DWORD remaining = static_cast<DWORD>(std::min<size_t>(count - offset, 65536));
        if (!ReadFile(pipe, destination + offset, remaining, &bytesRead, nullptr)) {
            return false;
        }
        if (bytesRead == 0) {
            return false;
        }
        offset += bytesRead;
    }
    return offset == count;
}

AdbCommandResult ExecuteProcessCapture(
    const std::string& exePath,
    const std::vector<std::string>& args,
    uint32_t timeoutMs) {
    AdbCommandResult result;

    SECURITY_ATTRIBUTES sa{};
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;

    HANDLE readPipe = nullptr;
    HANDLE writePipe = nullptr;
    if (!CreatePipe(&readPipe, &writePipe, &sa, 0)) {
        return result;
    }
    SetHandleInformation(readPipe, HANDLE_FLAG_INHERIT, 0);

    HANDLE nulIn = CreateFileA(
        "NUL",
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        &sa,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);

    std::string cmdLine = QuoteWin32Arg(exePath);
    for (const auto& arg : args) {
        cmdLine.push_back(' ');
        cmdLine += QuoteWin32Arg(arg);
    }

    STARTUPINFOA si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = (nulIn != INVALID_HANDLE_VALUE) ? nulIn : GetStdHandle(STD_INPUT_HANDLE);
    si.hStdOutput = writePipe;
    si.hStdError = writePipe;

    PROCESS_INFORMATION pi{};
    std::vector<char> mutableCmd(cmdLine.begin(), cmdLine.end());
    mutableCmd.push_back('\0');

    const BOOL created = CreateProcessA(
        exePath.c_str(),
        mutableCmd.data(),
        nullptr,
        nullptr,
        TRUE,
        CREATE_NO_WINDOW,
        nullptr,
        nullptr,
        &si,
        &pi);

    CloseHandle(writePipe);
    if (nulIn != INVALID_HANDLE_VALUE) {
        CloseHandle(nulIn);
    }

    if (!created) {
        CloseHandle(readPipe);
        return result;
    }

    result.launched = true;
    CloseHandle(pi.hThread);

    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeoutMs);
    char chunk[4096];
    bool processDone = false;

    while (true) {
        DWORD available = 0;
        while (PeekNamedPipe(readPipe, nullptr, 0, nullptr, &available, nullptr) && available > 0) {
            DWORD bytesRead = 0;
            const DWORD toRead = std::min<DWORD>(available, static_cast<DWORD>(sizeof(chunk)));
            if (!ReadFile(readPipe, chunk, toRead, &bytesRead, nullptr) || bytesRead == 0) {
                break;
            }
            result.output.append(chunk, bytesRead);
            available = 0;
        }

        if (processDone) {
            break;
        }

        const DWORD waitResult = WaitForSingleObject(pi.hProcess, 20);
        if (waitResult == WAIT_OBJECT_0) {
            processDone = true;
            // One more drain pass after process exits.
            continue;
        }

        if (std::chrono::steady_clock::now() >= deadline) {
            result.timedOut = true;
            TerminateProcess(pi.hProcess, 1);
            WaitForSingleObject(pi.hProcess, 1000);
            break;
        }
    }

    DWORD exitCode = 1;
    if (GetExitCodeProcess(pi.hProcess, &exitCode)) {
        result.exitCode = exitCode;
    }

    CloseHandle(pi.hProcess);
    CloseHandle(readPipe);
    return result;
}

} // namespace

std::map<std::string, std::string> ParseAdbDeviceList(std::string_view payload) {
    std::map<std::string, std::string> devices;
    size_t start = 0;
    while (start < payload.size()) {
        size_t end = payload.find('\n', start);
        if (end == std::string_view::npos) {
            end = payload.size();
        }
        std::string_view line = payload.substr(start, end - start);
        if (!line.empty() && line.back() == '\r') {
            line.remove_suffix(1);
        }
        const size_t tab = line.find('\t');
        if (tab != std::string_view::npos) {
            const std::string serial = TrimWhitespace(line.substr(0, tab));
            std::string_view rest = line.substr(tab + 1);
            size_t stateStart = 0;
            while (stateStart < rest.size() && (rest[stateStart] == ' ' || rest[stateStart] == '\t')) {
                ++stateStart;
            }
            size_t stateEnd = stateStart;
            while (stateEnd < rest.size() && rest[stateEnd] != ' ' && rest[stateEnd] != '\t' && rest[stateEnd] != '\r') {
                ++stateEnd;
            }
            const std::string state(rest.substr(stateStart, stateEnd - stateStart));
            if (!serial.empty() && !state.empty()) {
                devices[serial] = state;
            }
        }
        start = (end < payload.size()) ? end + 1 : payload.size();
    }
    return devices;
}

AndroidAppVersion ParseDumpsysPackageVersion(std::string_view dumpsysOutput) {
    AndroidAppVersion info;
    if (dumpsysOutput.empty() ||
        dumpsysOutput.find("Unable to find package") != std::string_view::npos) {
        return info;
    }

    size_t start = 0;
    while (start < dumpsysOutput.size()) {
        size_t end = dumpsysOutput.find('\n', start);
        if (end == std::string_view::npos) {
            end = dumpsysOutput.size();
        }
        std::string_view line = dumpsysOutput.substr(start, end - start);
        if (!line.empty() && line.back() == '\r') {
            line.remove_suffix(1);
        }

        if (info.versionCode == 0) {
            const size_t pos = line.find("versionCode=");
            if (pos != std::string_view::npos) {
                std::string_view tail = line.substr(pos + 12);
                int parsed = 0;
                const auto res = std::from_chars(tail.data(), tail.data() + tail.size(), parsed);
                if (res.ec == std::errc{} && parsed > 0) {
                    info.versionCode = parsed;
                    info.installed = true;
                }
            }
        }

        if (info.versionName.empty()) {
            const size_t pos = line.find("versionName=");
            if (pos != std::string_view::npos) {
                std::string_view tail = line.substr(pos + 12);
                size_t tokenEnd = 0;
                while (tokenEnd < tail.size() && tail[tokenEnd] != ' ' && tail[tokenEnd] != '\t' && tail[tokenEnd] != '\r') {
                    ++tokenEnd;
                }
                if (tokenEnd > 0) {
                    info.versionName = std::string(tail.substr(0, tokenEnd));
                    info.installed = true;
                }
            }
        }

        if (info.versionCode > 0 && !info.versionName.empty()) {
            break;
        }
        start = (end < dumpsysOutput.size()) ? end + 1 : dumpsysOutput.size();
    }

    return info;
}

std::string QuoteWin32Arg(std::string_view arg) {
    if (!arg.empty() && arg.find_first_of(" \t\n\v\"") == std::string_view::npos) {
        return std::string(arg);
    }
    std::string out;
    out.push_back('"');
    size_t backslashes = 0;
    for (char ch : arg) {
        if (ch == '\\') {
            ++backslashes;
        } else if (ch == '"') {
            out.append(backslashes * 2 + 1, '\\');
            out.push_back('"');
            backslashes = 0;
        } else {
            out.append(backslashes, '\\');
            backslashes = 0;
            out.push_back(ch);
        }
    }
    out.append(backslashes * 2, '\\');
    out.push_back('"');
    return out;
}

std::string ResolveAdbExecutable(std::string_view explicitPath) {
    if (!explicitPath.empty()) {
        const std::string candidate(explicitPath);
        if (FileExists(candidate)) {
            return candidate;
        }
    }

    char found[MAX_PATH]{};
    if (SearchPathA(nullptr, "adb.exe", nullptr, MAX_PATH, found, nullptr) > 0) {
        return std::string(found);
    }

    const std::vector<std::string> sdkRoots = {
        GetEnvString("ANDROID_HOME"),
        GetEnvString("ANDROID_SDK_ROOT"),
        [&]() {
            const std::string localAppData = GetEnvString("LOCALAPPDATA");
            return localAppData.empty() ? std::string{} : localAppData + "\\Android\\Sdk";
        }(),
    };
    for (const auto& root : sdkRoots) {
        if (root.empty()) {
            continue;
        }
        const std::string candidate = root + "\\platform-tools\\adb.exe";
        if (FileExists(candidate)) {
            return candidate;
        }
    }
    return {};
}

AdbWatcher::AdbWatcher(AdbWatcherConfig config)
    : config_(std::move(config)),
      adbPath_(ResolveAdbExecutable(config_.explicitAdbPath)) {}

AdbWatcher::~AdbWatcher() {
    Stop(false);
}

void AdbWatcher::Log(const std::string& message) const {
    if (config_.onLog) {
        config_.onLog(message);
    } else {
        std::cout << message << '\n';
    }
}

void AdbWatcher::Start() {
    if (started_.exchange(true)) {
        return;
    }
    if (adbPath_.empty()) {
        Log("[ADB][WARN] adb.exe not found; run `adb reverse tcp:" + std::to_string(config_.port) +
            " tcp:" + std::to_string(config_.port) + "` manually or pass --adb <path>");
        started_.store(false);
        return;
    }
    stop_.store(false);
    Log("[ADB] watching devices with " + adbPath_);
    workerThread_ = std::thread(&AdbWatcher::WorkerLoop, this);
    watchThread_ = std::thread(&AdbWatcher::WatchLoop, this);
}

void AdbWatcher::Stop(bool removeReverse) {
    if (!started_.exchange(false)) {
        return;
    }
    stop_.store(true);
    TerminateTrackProcess();
    {
        std::lock_guard lock(taskMutex_);
        tasks_.clear();
    }
    taskCv_.notify_all();

    if (watchThread_.joinable()) {
        watchThread_.join();
    }
    if (workerThread_.joinable()) {
        workerThread_.join();
    }

    if (removeReverse) {
        RemoveReverseRules();
    }
    UpdateDevices({});
}

void AdbWatcher::RemoveReverseRules() {
    if (adbPath_.empty()) {
        return;
    }
    const auto snapshot = devices();
    const std::string rule = "tcp:" + std::to_string(config_.port);
    for (const auto& [serial, state] : snapshot) {
        if (state == "device") {
            const auto res = RunAdb(serial, {"reverse", "--remove", rule}, 5000);
            if (res.launched && res.exitCode == 0) {
                Log("[ADB] removed reverse " + rule + " on " + serial);
            }
        }
    }
}

void AdbWatcher::ReprepareConnectedDevices() {
    if (!started_.load() || stop_.load()) {
        return;
    }
    const auto snapshot = devices();
    for (const auto& [serial, state] : snapshot) {
        if (state == "device") {
            EnqueueTask(TaskKind::Prepare, serial);
        }
    }
}

std::map<std::string, std::string> AdbWatcher::devices() const {
    std::lock_guard lock(devicesMutex_);
    return devices_;
}

void AdbWatcher::EnqueueTask(TaskKind kind, const std::string& serial) {
    {
        std::lock_guard lock(taskMutex_);
        tasks_.push_back(DeviceTask{kind, serial});
    }
    taskCv_.notify_one();
}

void AdbWatcher::WorkerLoop() {
    while (true) {
        DeviceTask task;
        {
            std::unique_lock lock(taskMutex_);
            taskCv_.wait(lock, [this] { return stop_.load() || !tasks_.empty(); });
            if (stop_.load()) {
                break;
            }
            task = std::move(tasks_.front());
            tasks_.pop_front();
        }
        if (task.kind == TaskKind::Prepare) {
            if (!config_.isEnabled || config_.isEnabled()) {
                PrepareDevice(task.serial);
            }
        } else if (task.kind == TaskKind::RemoveReverse) {
            const std::string rule = "tcp:" + std::to_string(config_.port);
            RunAdb(task.serial, {"reverse", "--remove", rule}, 5000);
        }
    }
}

void AdbWatcher::TerminateTrackProcess() {
    std::lock_guard lock(trackProcMutex_);
    if (trackProcessHandle_ != nullptr) {
        TerminateProcess(static_cast<HANDLE>(trackProcessHandle_), 1);
    }
}

void AdbWatcher::WatchLoop() {
    size_t attempt = 0;
    while (!stop_.load()) {
        SECURITY_ATTRIBUTES sa{};
        sa.nLength = sizeof(sa);
        sa.bInheritHandle = TRUE;

        HANDLE readPipe = nullptr;
        HANDLE writePipe = nullptr;
        if (!CreatePipe(&readPipe, &writePipe, &sa, 0)) {
            Log("[ADB][WARN] CreatePipe failed for adb track-devices");
        } else {
            SetHandleInformation(readPipe, HANDLE_FLAG_INHERIT, 0);

            HANDLE nulIn = CreateFileA("NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
            HANDLE nulErr = CreateFileA("NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);

            std::string cmdLine = QuoteWin32Arg(adbPath_) + " track-devices";
            std::vector<char> mutableCmd(cmdLine.begin(), cmdLine.end());
            mutableCmd.push_back('\0');

            STARTUPINFOA si{};
            si.cb = sizeof(si);
            si.dwFlags = STARTF_USESTDHANDLES;
            si.hStdInput = (nulIn != INVALID_HANDLE_VALUE) ? nulIn : GetStdHandle(STD_INPUT_HANDLE);
            si.hStdOutput = writePipe;
            si.hStdError = (nulErr != INVALID_HANDLE_VALUE) ? nulErr : writePipe;

            PROCESS_INFORMATION pi{};
            const BOOL created = CreateProcessA(
                adbPath_.c_str(),
                mutableCmd.data(),
                nullptr,
                nullptr,
                TRUE,
                CREATE_NO_WINDOW,
                nullptr,
                nullptr,
                &si,
                &pi);

            CloseHandle(writePipe);
            if (nulIn != INVALID_HANDLE_VALUE) {
                CloseHandle(nulIn);
            }
            if (nulErr != INVALID_HANDLE_VALUE) {
                CloseHandle(nulErr);
            }

            if (!created) {
                CloseHandle(readPipe);
                Log("[ADB][WARN] cannot launch adb track-devices (error " + std::to_string(GetLastError()) + ")");
            } else {
                CloseHandle(pi.hThread);
                {
                    std::lock_guard lock(trackProcMutex_);
                    trackProcessHandle_ = pi.hProcess;
                }

                const bool received = ReadTrackMessages(readPipe);

                {
                    std::lock_guard lock(trackProcMutex_);
                    trackProcessHandle_ = nullptr;
                }
                CloseHandle(readPipe);
                if (stop_.load()) {
                    TerminateProcess(pi.hProcess, 1);
                }
                WaitForSingleObject(pi.hProcess, 3000);
                CloseHandle(pi.hProcess);

                if (received) {
                    attempt = 0;
                }
            }
        }

        if (stop_.load()) {
            break;
        }
        UpdateDevices({});
        const uint32_t delayMs = kRestartBackoffMs[std::min(attempt, kRestartBackoffMs.size() - 1)];
        ++attempt;
        const uint32_t stepMs = 100;
        for (uint32_t waited = 0; waited < delayMs && !stop_.load(); waited += stepMs) {
            Sleep(std::min(stepMs, delayMs - waited));
        }
    }
}

bool AdbWatcher::ReadTrackMessages(void* stdoutReadHandle) {
    HANDLE pipe = static_cast<HANDLE>(stdoutReadHandle);
    bool received = false;
    while (!stop_.load()) {
        char header[4]{};
        if (!ReadExactFromPipe(pipe, header, sizeof(header), stop_)) {
            return received;
        }
        size_t length = 0;
        const auto parsed = std::from_chars(header, header + sizeof(header), length, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != header + sizeof(header)) {
            Log("[ADB][WARN] unexpected adb track-devices header: " + std::string(header, sizeof(header)));
            return received;
        }
        std::string payload;
        if (length > 0) {
            payload.resize(length);
            if (!ReadExactFromPipe(pipe, payload.data(), length, stop_)) {
                return received;
            }
        }
        received = true;
        auto parsedDevices = ParseAdbDeviceList(payload);
        if (!config_.serialFilter.empty()) {
            std::map<std::string, std::string> filtered;
            const auto it = parsedDevices.find(config_.serialFilter);
            if (it != parsedDevices.end()) {
                filtered.emplace(it->first, it->second);
            }
            parsedDevices = std::move(filtered);
        }
        UpdateDevices(std::move(parsedDevices));
    }
    return received;
}

void AdbWatcher::UpdateDevices(std::map<std::string, std::string> nextDevices) {
    std::map<std::string, std::string> previous;
    {
        std::lock_guard lock(devicesMutex_);
        if (nextDevices == devices_) {
            return;
        }
        previous = std::move(devices_);
        devices_ = nextDevices;
    }

    for (const auto& [serial, state] : nextDevices) {
        const auto prevIt = previous.find(serial);
        if (prevIt == previous.end() || prevIt->second != state) {
            Log("[ADB] device " + serial + ": " + state);
            if (state == "device" && !stop_.load()) {
                EnqueueTask(TaskKind::Prepare, serial);
            } else if (prevIt != previous.end() && prevIt->second == "device" && config_.onDeviceDisconnected) {
                config_.onDeviceDisconnected(serial);
            }
        }
    }
    for (const auto& [serial, prevState] : previous) {
        if (nextDevices.find(serial) == nextDevices.end()) {
            Log("[ADB] device " + serial + ": gone");
            if (prevState == "device" && config_.onDeviceDisconnected) {
                config_.onDeviceDisconnected(serial);
            }
        }
    }
    if (config_.onDevicesChanged) {
        config_.onDevicesChanged(nextDevices);
    }
}

void AdbWatcher::PrepareDevice(const std::string& serial) {
    const std::string rule = "tcp:" + std::to_string(config_.port);
    const auto rev = RunAdb(serial, {"reverse", rule, rule}, 10000);
    if (!rev.launched || rev.timedOut || rev.exitCode != 0) {
        const std::string detail = TrimWhitespace(rev.output);
        Log("[ADB][WARN] adb reverse on " + serial + " failed: " + (detail.empty() ? "unknown error" : detail));
        return;
    }
    Log("[ADB] reverse " + rule + " installed on " + serial);

    CheckAppVersion(serial);

    if (config_.autoLaunchEnabled && config_.autoLaunchEnabled()) {
        AutoLaunchApp(serial);
    }
}

void AdbWatcher::CheckAppVersion(const std::string& serial) {
    if (config_.androidPackage.empty()) {
        return;
    }
    const auto dump = RunAdb(serial, {"shell", "dumpsys", "package", config_.androidPackage}, 10000);
    if (!dump.launched || dump.timedOut) {
        Log("[ADB][WARN] could not check Android app version on " + serial);
        return;
    }
    const AndroidAppVersion version = ParseDumpsysPackageVersion(dump.output);
    if (!version.installed) {
        Log("[ADB][WARN] Extendo app (" + config_.androidPackage + ") is not installed on " + serial +
            "; install extendo-" + config_.expectedVersionName + ".apk");
    } else if ((!config_.expectedVersionName.empty() && version.versionName != config_.expectedVersionName) ||
               (config_.expectedVersionCode > 0 && version.versionCode != config_.expectedVersionCode)) {
        Log("[ADB][WARN] Extendo app on " + serial + " is " + version.versionName +
            " (code " + std::to_string(version.versionCode) + "), expected " +
            config_.expectedVersionName + " (code " + std::to_string(config_.expectedVersionCode) + ")");
    } else {
        Log("[ADB] Extendo app on " + serial + ": " + version.versionName +
            " (code " + std::to_string(version.versionCode) + ")");
    }
    if (config_.onAppVersionChecked) {
        config_.onAppVersionChecked(serial, version);
    }
}

void AdbWatcher::AutoLaunchApp(const std::string& serial) {
    if (config_.androidPackage.empty()) {
        return;
    }
    const std::string component = config_.androidPackage + "/.MainActivity";
    // Same semantics as hosts/linux/extendo/adb.py: avoid relaunching when already
    // resumed in front (which triggers an unnecessary reconnect); otherwise wake and
    // bring/launch via the launcher intent.
    const std::string shellCmd =
        "dumpsys activity activities 2>/dev/null | grep -q 'topResumedActivity=.*" +
        config_.androidPackage +
        "/' && echo running || { input keyevent KEYCODE_WAKEUP; am start -a android.intent.action.MAIN "
        "-c android.intent.category.LAUNCHER -n " +
        component + " >/dev/null && echo opened; }";

    const auto res = RunAdb(serial, {"shell", shellCmd}, 10000);
    const std::string outcome = TrimWhitespace(res.output);
    if (res.launched && !res.timedOut && !outcome.empty()) {
        Log("[ADB] Android app on " + serial + ": " + outcome);
    } else {
        Log("[ADB][WARN] cannot open " + component + " on " + serial +
            "; is the Extendo app installed? (adb install extendo-" + config_.expectedVersionName + ".apk)");
    }
}

AdbCommandResult AdbWatcher::RunAdb(
    const std::string& serial,
    const std::vector<std::string>& args,
    uint32_t timeoutMs) const {
    std::vector<std::string> fullArgs;
    fullArgs.reserve(args.size() + 2);
    if (!serial.empty()) {
        fullArgs.push_back("-s");
        fullArgs.push_back(serial);
    }
    fullArgs.insert(fullArgs.end(), args.begin(), args.end());
    return ExecuteProcessCapture(adbPath_, fullArgs, timeoutMs);
}

} // namespace extendo
