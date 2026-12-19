#include "AdbWatcher.h"
#include "BuildInfo.h"
#include "HostConstants.h"

#include <cstdlib>
#include <iostream>
#include <string>

namespace {

int g_failures = 0;

void Expect(bool condition, const char* expr, int line) {
    if (!condition) {
        std::cerr << "[FAIL] line " << line << ": " << expr << '\n';
        ++g_failures;
    }
}

#define EXPECT(cond) Expect((cond), #cond, __LINE__)

void TestParseAdbDeviceList() {
    EXPECT(extendo::ParseAdbDeviceList("").empty());

    const auto single = extendo::ParseAdbDeviceList("ABC123\tdevice\n");
    EXPECT(single.size() == 1);
    EXPECT(single.at("ABC123") == "device");

    const auto multi = extendo::ParseAdbDeviceList(
        "SER01\tdevice usb:1-2 product:pad\r\n"
        "SER02\tunauthorized\r\n"
        "SER03\toffline\n"
        "\n"
        "malformed-line-no-tab\n");
    EXPECT(multi.size() == 3);
    EXPECT(multi.at("SER01") == "device");
    EXPECT(multi.at("SER02") == "unauthorized");
    EXPECT(multi.at("SER03") == "offline");
}

void TestParseDumpsysPackageVersion() {
    const auto missing = extendo::ParseDumpsysPackageVersion("Unable to find package: io.github.evan00144.extendo\n");
    EXPECT(!missing.installed);
    EXPECT(missing.versionCode == 0);
    EXPECT(missing.versionName.empty());

    const auto empty = extendo::ParseDumpsysPackageVersion("");
    EXPECT(!empty.installed);

    const std::string sample =
        "Packages:\n"
        "  Package [io.github.evan00144.extendo] (abc123):\n"
        "    userId=10234\n"
        "    versionCode=22 minSdk=29 targetSdk=35\n"
        "    versionName=0.22.0\r\n"
        "    splits=[base]\n";
    const auto parsed = extendo::ParseDumpsysPackageVersion(sample);
    EXPECT(parsed.installed);
    EXPECT(parsed.versionCode == 22);
    EXPECT(parsed.versionName == "0.22.0");
}

void TestQuoteWin32Arg() {
    EXPECT(extendo::QuoteWin32Arg("reverse") == "reverse");
    EXPECT(extendo::QuoteWin32Arg("tcp:5000") == "tcp:5000");
    EXPECT(extendo::QuoteWin32Arg("hello world") == "\"hello world\"");
    EXPECT(extendo::QuoteWin32Arg("a\"b") == "\"a\\\"b\"");
    EXPECT(extendo::QuoteWin32Arg("") == "\"\"");
}

void TestConstantsAndBuildInfo() {
    // Must hold at least one full IDR keyframe (~100+ KB).
    EXPECT(extendo::kClientSendBufferBytes >= 256 * 1024);
    EXPECT(std::string(UsbMonitorBuild::kProductName) == "Extendo");
    EXPECT(std::string(UsbMonitorBuild::kAndroidPackage) == "io.github.evan00144.extendo");
    EXPECT(std::string(UsbMonitorBuild::kVersion) == "0.22.0");
    EXPECT(UsbMonitorBuild::kVersionCode == 22);
    EXPECT(std::string(UsbMonitorBuild::kDriverVersion) == "1.18.0.0");
}

} // namespace

int main() {
    TestParseAdbDeviceList();
    TestParseDumpsysPackageVersion();
    TestQuoteWin32Arg();
    TestConstantsAndBuildInfo();

    if (g_failures != 0) {
        std::cerr << "[TESTS] FAILED (" << g_failures << " assertion(s))\n";
        return 1;
    }
    std::cout << "[TESTS] PASS (all host unit tests passed)\n";
    return 0;
}
