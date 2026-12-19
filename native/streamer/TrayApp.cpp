#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include "TrayApp.h"
#include "ResourceIds.h"

#include <windows.h>
#include <shellapi.h>

#include <algorithm>
#include <cwchar>
#include <vector>

namespace extendo {
namespace {

constexpr wchar_t kTrayWindowClass[] = L"ExtendoHostTrayWindowClass";
constexpr wchar_t kRunRegSubKey[] = L"Software\\Microsoft\\Windows\\CurrentVersion\\Run";
constexpr wchar_t kRunRegValueName[] = L"ExtendoHost";
constexpr UINT kTrayIconId = 1;
constexpr UINT kMsgTrayCallback = WM_APP + 1;
constexpr UINT kMsgUpdateTooltip = WM_APP + 2;

enum MenuCommand : UINT {
    kCmdToggleEnabled = 1001,
    kCmdToggleAutoLaunch = 1002,
    kCmdToggleAutostart = 1003,
    kCmdOpenLog = 1004,
    kCmdExit = 1005,
};

std::wstring Utf8ToWide(const std::string& input) {
    if (input.empty()) {
        return {};
    }
    const int needed = MultiByteToWideChar(
        CP_UTF8, 0, input.data(), static_cast<int>(input.size()), nullptr, 0);
    if (needed <= 0) {
        return {};
    }
    std::wstring result(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(
        CP_UTF8, 0, input.data(), static_cast<int>(input.size()), result.data(), needed);
    return result;
}

std::wstring GetExecutablePathWide() {
    std::wstring buffer(MAX_PATH, L'\0');
    while (true) {
        const DWORD len = GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
        if (len == 0) {
            return {};
        }
        if (len < buffer.size() - 1) {
            buffer.resize(len);
            return buffer;
        }
        buffer.resize(buffer.size() * 2);
    }
}

void CopyTipText(wchar_t (&dest)[128], const std::wstring& src) {
    const size_t maxChars = 127;
    const size_t count = std::min(src.size(), maxChars);
    std::wmemcpy(dest, src.data(), count);
    dest[count] = L'\0';
}

} // namespace

bool IsAutostartEnabled() {
    HKEY key = nullptr;
    if (RegOpenKeyExW(HKEY_CURRENT_USER, kRunRegSubKey, 0, KEY_QUERY_VALUE, &key) != ERROR_SUCCESS) {
        return false;
    }
    DWORD type = 0;
    DWORD size = 0;
    const LONG res = RegQueryValueExW(key, kRunRegValueName, nullptr, &type, nullptr, &size);
    RegCloseKey(key);
    return res == ERROR_SUCCESS && (type == REG_SZ || type == REG_EXPAND_SZ) && size > sizeof(wchar_t);
}

bool SetAutostartEnabled(bool enabled, const std::string& args, std::string& error) {
    HKEY key = nullptr;
    const LONG opened = RegCreateKeyExW(
        HKEY_CURRENT_USER,
        kRunRegSubKey,
        0,
        nullptr,
        REG_OPTION_NON_VOLATILE,
        KEY_SET_VALUE,
        nullptr,
        &key,
        nullptr);
    if (opened != ERROR_SUCCESS) {
        error = "RegCreateKeyExW(Run) failed with error " + std::to_string(opened);
        return false;
    }

    LONG status = ERROR_SUCCESS;
    if (enabled) {
        const std::wstring exePath = GetExecutablePathWide();
        if (exePath.empty()) {
            RegCloseKey(key);
            error = "GetModuleFileNameW failed";
            return false;
        }
        std::wstring command = L"\"" + exePath + L"\"";
        if (!args.empty()) {
            command += L" " + Utf8ToWide(args);
        }
        const DWORD byteLen = static_cast<DWORD>((command.size() + 1) * sizeof(wchar_t));
        status = RegSetValueExW(
            key,
            kRunRegValueName,
            0,
            REG_SZ,
            reinterpret_cast<const BYTE*>(command.c_str()),
            byteLen);
    } else {
        status = RegDeleteValueW(key, kRunRegValueName);
        if (status == ERROR_FILE_NOT_FOUND) {
            status = ERROR_SUCCESS;
        }
    }

    RegCloseKey(key);
    if (status != ERROR_SUCCESS) {
        error = "updating Windows Run key failed with error " + std::to_string(status);
        return false;
    }
    return true;
}

void ShowTrayErrorDialog(const std::string& title, const std::string& message) {
    MessageBoxW(
        nullptr,
        Utf8ToWide(message).c_str(),
        Utf8ToWide(title).c_str(),
        MB_OK | MB_ICONERROR | MB_SETFOREGROUND);
}

TrayApp::TrayApp(TrayConfig config) : config_(std::move(config)) {}

TrayApp::~TrayApp() {
    Stop();
}

bool TrayApp::Start() {
    if (running_.exchange(true)) {
        return true;
    }
    startedOk_.store(false);
    readyEvent_ = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (readyEvent_ == nullptr) {
        running_.store(false);
        return false;
    }
    uiThread_ = std::thread(&TrayApp::UiThreadMain, this);
    WaitForSingleObject(static_cast<HANDLE>(readyEvent_), 5000);
    CloseHandle(static_cast<HANDLE>(readyEvent_));
    readyEvent_ = nullptr;
    if (!startedOk_.load()) {
        Stop();
        return false;
    }
    return true;
}

void TrayApp::Stop() {
    if (!running_.exchange(false)) {
        return;
    }
    if (hwnd_ != nullptr) {
        PostMessageW(static_cast<HWND>(hwnd_), WM_CLOSE, 0, 0);
    }
    if (uiThread_.joinable()) {
        uiThread_.join();
    }
    hwnd_ = nullptr;
}

void TrayApp::SetStatus(const std::string& statusLine, const std::string& detailLine) {
    {
        std::lock_guard lock(statusMutex_);
        statusLine_ = statusLine;
        detailLine_ = detailLine;
    }
    if (hwnd_ != nullptr) {
        PostMessageW(static_cast<HWND>(hwnd_), kMsgUpdateTooltip, 0, 0);
    }
}

void TrayApp::UiThreadMain() {
    const HINSTANCE instance = GetModuleHandleW(nullptr);
    taskbarCreatedMsg_ = RegisterWindowMessageW(L"TaskbarCreated");

    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = reinterpret_cast<WNDPROC>(&TrayApp::WindowProc);
    wc.hInstance = instance;
    wc.lpszClassName = kTrayWindowClass;
    wc.hIcon = LoadIconW(instance, MAKEINTRESOURCEW(IDI_EXTENDO_APP));
    if (wc.hIcon == nullptr) {
        wc.hIcon = LoadIconW(nullptr, reinterpret_cast<LPCWSTR>(IDI_APPLICATION));
    }
    RegisterClassExW(&wc);

    HWND window = CreateWindowExW(
        0,
        kTrayWindowClass,
        L"Extendo Host",
        WS_OVERLAPPED,
        0,
        0,
        0,
        0,
        nullptr,
        nullptr,
        instance,
        this);

    if (window == nullptr) {
        if (readyEvent_ != nullptr) {
            SetEvent(static_cast<HANDLE>(readyEvent_));
        }
        return;
    }

    hwnd_ = window;
    AddIcon();
    startedOk_.store(true);
    if (readyEvent_ != nullptr) {
        SetEvent(static_cast<HANDLE>(readyEvent_));
    }

    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    RemoveIcon();
    hwnd_ = nullptr;
    UnregisterClassW(kTrayWindowClass, instance);
}

void TrayApp::AddIcon() {
    if (hwnd_ == nullptr) {
        return;
    }
    const HINSTANCE instance = GetModuleHandleW(nullptr);
    HICON icon = static_cast<HICON>(LoadImageW(
        instance,
        MAKEINTRESOURCEW(IDI_EXTENDO_APP),
        IMAGE_ICON,
        GetSystemMetrics(SM_CXSMICON),
        GetSystemMetrics(SM_CYSMICON),
        LR_DEFAULTCOLOR));
    if (icon == nullptr) {
        icon = LoadIconW(nullptr, reinterpret_cast<LPCWSTR>(IDI_APPLICATION));
    }

    NOTIFYICONDATAW nid{};
    nid.cbSize = sizeof(nid);
    nid.hWnd = static_cast<HWND>(hwnd_);
    nid.uID = kTrayIconId;
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
    nid.uCallbackMessage = kMsgTrayCallback;
    nid.hIcon = icon;

    std::string status;
    {
        std::lock_guard lock(statusMutex_);
        status = statusLine_;
    }
    const std::wstring tip = Utf8ToWide(config_.appTitle + " " + config_.appVersion + " - " + status);
    CopyTipText(nid.szTip, tip);

    Shell_NotifyIconW(NIM_ADD, &nid);
    if (icon != nullptr) {
        DestroyIcon(icon);
    }
}

void TrayApp::UpdateIconTooltip() {
    if (hwnd_ == nullptr) {
        return;
    }
    std::string status;
    std::string detail;
    {
        std::lock_guard lock(statusMutex_);
        status = statusLine_;
        detail = detailLine_;
    }
    std::string tipUtf8 = config_.appTitle + " " + config_.appVersion + " - " + status;
    if (!detail.empty()) {
        tipUtf8 += "\n" + detail;
    }

    NOTIFYICONDATAW nid{};
    nid.cbSize = sizeof(nid);
    nid.hWnd = static_cast<HWND>(hwnd_);
    nid.uID = kTrayIconId;
    nid.uFlags = NIF_TIP;
    CopyTipText(nid.szTip, Utf8ToWide(tipUtf8));
    Shell_NotifyIconW(NIM_MODIFY, &nid);
}

void TrayApp::RemoveIcon() {
    if (hwnd_ == nullptr) {
        return;
    }
    NOTIFYICONDATAW nid{};
    nid.cbSize = sizeof(nid);
    nid.hWnd = static_cast<HWND>(hwnd_);
    nid.uID = kTrayIconId;
    Shell_NotifyIconW(NIM_DELETE, &nid);
}

void TrayApp::ShowContextMenu() {
    if (hwnd_ == nullptr) {
        return;
    }
    HMENU menu = CreatePopupMenu();
    if (menu == nullptr) {
        return;
    }

    std::string status;
    std::string detail;
    {
        std::lock_guard lock(statusMutex_);
        status = statusLine_;
        detail = detailLine_;
    }

    const std::wstring header = Utf8ToWide(config_.appTitle + " " + config_.appVersion + " — " + status);
    AppendMenuW(menu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, header.c_str());
    if (!detail.empty()) {
        AppendMenuW(menu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, Utf8ToWide(detail).c_str());
    }
    AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);

    const bool enabled = !config_.callbacks.isEnabled || config_.callbacks.isEnabled();
    AppendMenuW(
        menu,
        MF_STRING | (enabled ? MF_CHECKED : MF_UNCHECKED),
        kCmdToggleEnabled,
        enabled ? L"Enabled (turn off)" : L"Enabled (turn on)");

    const bool autoLaunch = config_.callbacks.isAutoLaunch && config_.callbacks.isAutoLaunch();
    AppendMenuW(
        menu,
        MF_STRING | (autoLaunch ? MF_CHECKED : MF_UNCHECKED),
        kCmdToggleAutoLaunch,
        L"Auto-launch Android app");

    const bool autostart = IsAutostartEnabled();
    AppendMenuW(
        menu,
        MF_STRING | (autostart ? MF_CHECKED : MF_UNCHECKED),
        kCmdToggleAutostart,
        L"Start on Windows login");

    AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
    if (!config_.logFilePath.empty()) {
        AppendMenuW(menu, MF_STRING, kCmdOpenLog, L"Open log file");
    }
    AppendMenuW(menu, MF_STRING, kCmdExit, L"Exit");

    POINT pt{};
    GetCursorPos(&pt);
    SetForegroundWindow(static_cast<HWND>(hwnd_));
    const UINT cmd = TrackPopupMenu(
        menu,
        TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
        pt.x,
        pt.y,
        0,
        static_cast<HWND>(hwnd_),
        nullptr);
    PostMessageW(static_cast<HWND>(hwnd_), WM_NULL, 0, 0);
    DestroyMenu(menu);

    switch (cmd) {
        case kCmdToggleEnabled:
            if (config_.callbacks.onToggleEnabled) {
                config_.callbacks.onToggleEnabled(!enabled);
            }
            break;
        case kCmdToggleAutoLaunch:
            if (config_.callbacks.onToggleAutoLaunch) {
                config_.callbacks.onToggleAutoLaunch(!autoLaunch);
            }
            break;
        case kCmdToggleAutostart: {
            std::string regErr;
            if (!SetAutostartEnabled(!autostart, config_.autostartArgs, regErr)) {
                ShowTrayErrorDialog("Extendo", "Could not update autostart setting: " + regErr);
            }
            break;
        }
        case kCmdOpenLog:
            OpenLogFile();
            break;
        case kCmdExit:
            if (config_.callbacks.onExitRequested) {
                config_.callbacks.onExitRequested();
            }
            break;
        default:
            break;
    }
}

void TrayApp::OpenLogFile() const {
    if (config_.logFilePath.empty()) {
        return;
    }
    const std::wstring path = Utf8ToWide(config_.logFilePath);
    ShellExecuteW(nullptr, L"open", path.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
}

long long __stdcall TrayApp::WindowProc(void* rawHwnd, unsigned int msg, unsigned long long wParam, long long lParam) {
    HWND hwnd = static_cast<HWND>(rawHwnd);
    TrayApp* self = reinterpret_cast<TrayApp*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));

    if (msg == WM_NCCREATE) {
        auto* create = reinterpret_cast<CREATESTRUCTW*>(lParam);
        self = static_cast<TrayApp*>(create->lpCreateParams);
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
        return DefWindowProcW(hwnd, msg, wParam, lParam);
    }

    if (self != nullptr) {
        if (self->taskbarCreatedMsg_ != 0 && msg == self->taskbarCreatedMsg_) {
            self->AddIcon();
            return 0;
        }
        if (msg == kMsgUpdateTooltip) {
            self->UpdateIconTooltip();
            return 0;
        }
        if (msg == kMsgTrayCallback) {
            const UINT eventMsg = LOWORD(lParam);
            if (eventMsg == WM_RBUTTONUP || eventMsg == WM_CONTEXTMENU || eventMsg == WM_LBUTTONUP) {
                self->ShowContextMenu();
            }
            return 0;
        }
        if (msg == WM_CLOSE) {
            DestroyWindow(hwnd);
            return 0;
        }
        if (msg == WM_DESTROY) {
            PostQuitMessage(0);
            return 0;
        }
    }

    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

} // namespace extendo
