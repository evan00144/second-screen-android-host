#pragma once

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace extendo {

struct AndroidAppVersion {
    bool installed = false;
    std::string versionName;
    int versionCode = 0;
};

struct AdbCommandResult {
    bool launched = false;
    bool timedOut = false;
    uint32_t exitCode = 1;
    std::string output;
};

// Pure helpers (unit-tested directly).
std::map<std::string, std::string> ParseAdbDeviceList(std::string_view payload);
AndroidAppVersion ParseDumpsysPackageVersion(std::string_view dumpsysOutput);
std::string QuoteWin32Arg(std::string_view arg);
std::string ResolveAdbExecutable(std::string_view explicitPath = {});

struct AdbWatcherConfig {
    uint16_t port = 5000;
    std::string serialFilter;
    std::string explicitAdbPath;
    std::string androidPackage;
    std::string expectedVersionName;
    int expectedVersionCode = 0;
    std::function<bool()> isEnabled;
    std::function<bool()> autoLaunchEnabled;
    std::function<void(const std::map<std::string, std::string>&)> onDevicesChanged;
    std::function<void(const std::string& serial, const AndroidAppVersion&)> onAppVersionChecked;
    std::function<void(const std::string& serial)> onDeviceDisconnected;
    std::function<void(const std::string& line)> onLog;
};

class AdbWatcher final {
public:
    explicit AdbWatcher(AdbWatcherConfig config);
    ~AdbWatcher();

    AdbWatcher(const AdbWatcher&) = delete;
    AdbWatcher& operator=(const AdbWatcher&) = delete;

    bool available() const noexcept { return !adbPath_.empty(); }
    const std::string& adbPath() const noexcept { return adbPath_; }

    void Start();
    void Stop(bool removeReverse = true);

    // Triggered when the user toggles the host Off / On from the tray.
    void RemoveReverseRules();
    void ReprepareConnectedDevices();

    std::map<std::string, std::string> devices() const;

private:
    enum class TaskKind {
        Prepare,
        RemoveReverse,
    };
    struct DeviceTask {
        TaskKind kind;
        std::string serial;
    };

    void Log(const std::string& message) const;
    void WatchLoop();
    void WorkerLoop();
    void EnqueueTask(TaskKind kind, const std::string& serial);
    bool ReadTrackMessages(void* stdoutReadHandle);
    void UpdateDevices(std::map<std::string, std::string> nextDevices);
    void PrepareDevice(const std::string& serial);
    void CheckAppVersion(const std::string& serial);
    void AutoLaunchApp(const std::string& serial);
    AdbCommandResult RunAdb(const std::string& serial, const std::vector<std::string>& args, uint32_t timeoutMs = 10000) const;
    void TerminateTrackProcess();

    AdbWatcherConfig config_;
    std::string adbPath_;

    std::atomic_bool stop_{false};
    std::atomic_bool started_{false};

    mutable std::mutex devicesMutex_;
    std::map<std::string, std::string> devices_;

    std::mutex trackProcMutex_;
    void* trackProcessHandle_ = nullptr; // HANDLE

    std::mutex taskMutex_;
    std::condition_variable taskCv_;
    std::deque<DeviceTask> tasks_;

    std::thread watchThread_;
    std::thread workerThread_;
};

} // namespace extendo
