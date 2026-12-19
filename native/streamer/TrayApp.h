#pragma once

#include <atomic>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

namespace extendo {

struct TrayCallbacks {
    std::function<bool()> isEnabled;
    std::function<void(bool)> onToggleEnabled;
    std::function<bool()> isAutoLaunch;
    std::function<void(bool)> onToggleAutoLaunch;
    std::function<void()> onExitRequested;
};

struct TrayConfig {
    std::string appTitle = "Extendo";
    std::string appVersion;
    std::string logFilePath;
    std::string autostartArgs = "--tray";
    TrayCallbacks callbacks;
};

bool IsAutostartEnabled();
bool SetAutostartEnabled(bool enabled, const std::string& args, std::string& error);
void ShowTrayErrorDialog(const std::string& title, const std::string& message);

class TrayApp final {
public:
    explicit TrayApp(TrayConfig config);
    ~TrayApp();

    TrayApp(const TrayApp&) = delete;
    TrayApp& operator=(const TrayApp&) = delete;

    bool Start();
    void Stop();

    void SetStatus(const std::string& statusLine, const std::string& detailLine = {});

private:
    void UiThreadMain();
    void AddIcon();
    void UpdateIconTooltip();
    void RemoveIcon();
    void ShowContextMenu();
    void OpenLogFile() const;

    static long long __stdcall WindowProc(void* hwnd, unsigned int msg, unsigned long long wParam, long long lParam);

    TrayConfig config_;
    std::atomic_bool running_{false};
    std::atomic_bool startedOk_{false};
    void* readyEvent_ = nullptr; // HANDLE
    void* hwnd_ = nullptr;       // HWND
    unsigned int taskbarCreatedMsg_ = 0;
    std::thread uiThread_;

    mutable std::mutex statusMutex_;
    std::string statusLine_ = "Starting...";
    std::string detailLine_;
};

} // namespace extendo
