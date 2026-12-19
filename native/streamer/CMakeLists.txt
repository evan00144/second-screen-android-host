cmake_minimum_required(VERSION 3.20)

project(extendo_host LANGUAGES CXX)

set(EXTENDO_VERSION_JSON "${CMAKE_CURRENT_SOURCE_DIR}/../../version.json")
if(NOT EXISTS "${EXTENDO_VERSION_JSON}")
    message(FATAL_ERROR "version.json not found at ${EXTENDO_VERSION_JSON}")
endif()
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${EXTENDO_VERSION_JSON}")

file(READ "${EXTENDO_VERSION_JSON}" EXTENDO_VERSION_RAW)
string(JSON EXTENDO_PRODUCT_NAME GET "${EXTENDO_VERSION_RAW}" productName)
string(JSON EXTENDO_ANDROID_PACKAGE GET "${EXTENDO_VERSION_RAW}" androidPackage)
string(JSON EXTENDO_VERSION GET "${EXTENDO_VERSION_RAW}" version)
string(JSON EXTENDO_VERSION_CODE GET "${EXTENDO_VERSION_RAW}" versionCode)
string(JSON EXTENDO_PHASE GET "${EXTENDO_VERSION_RAW}" phase)
string(JSON EXTENDO_DRIVER_VERSION GET "${EXTENDO_VERSION_RAW}" driverVersion)
string(JSON EXTENDO_HOST_BUILD GET "${EXTENDO_VERSION_RAW}" hostBuild)

string(REGEX MATCH "^([0-9]+)\\.([0-9]+)\\.([0-9]+)" _ver_match "${EXTENDO_VERSION}")
if(NOT _ver_match)
    message(FATAL_ERROR "Unsupported version format in version.json: ${EXTENDO_VERSION}")
endif()
set(EXTENDO_VER_MAJOR "${CMAKE_MATCH_1}")
set(EXTENDO_VER_MINOR "${CMAKE_MATCH_2}")
set(EXTENDO_VER_PATCH "${CMAKE_MATCH_3}")

set(EXTENDO_GENERATED_DIR "${CMAKE_CURRENT_BINARY_DIR}/generated")
file(MAKE_DIRECTORY "${EXTENDO_GENERATED_DIR}")
set(EXTENDO_ICON_PATH "${CMAKE_CURRENT_SOURCE_DIR}/extendo.ico")

configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/BuildInfo.h.in"
    "${EXTENDO_GENERATED_DIR}/BuildInfo.h"
    @ONLY
)
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/extendo-host.rc.in"
    "${EXTENDO_GENERATED_DIR}/extendo-host.rc"
    @ONLY
)

add_executable(extendo-host
    main.cpp
    AdbWatcher.cpp
    TrayApp.cpp
    "${EXTENDO_GENERATED_DIR}/extendo-host.rc"
)
target_include_directories(extendo-host PRIVATE
    "${EXTENDO_GENERATED_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}/../shared"
)

target_compile_features(extendo-host PRIVATE cxx_std_17)
target_compile_definitions(extendo-host PRIVATE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    _WIN32_WINNT=0x0A00
)

target_link_libraries(extendo-host PRIVATE
    ws2_32
    ole32
    oleaut32
    mf
    mfplat
    mfuuid
    wmcodecdspuuid
    advapi32
    d3d11
    dxgi
    user32
    gdi32
    shell32
)

# Keep the single-config and Visual Studio layouts consistent with the PRD.
set_target_properties(extendo-host PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}"
    RUNTIME_OUTPUT_DIRECTORY_DEBUG "${CMAKE_BINARY_DIR}"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}"
    RUNTIME_OUTPUT_DIRECTORY_RELWITHDEBINFO "${CMAKE_BINARY_DIR}"
    RUNTIME_OUTPUT_DIRECTORY_MINSIZEREL "${CMAKE_BINARY_DIR}"
)

enable_testing()
add_executable(extendo-host-tests
    tests.cpp
    AdbWatcher.cpp
)
target_include_directories(extendo-host-tests PRIVATE
    "${EXTENDO_GENERATED_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}/../shared"
)
target_compile_features(extendo-host-tests PRIVATE cxx_std_17)
target_compile_definitions(extendo-host-tests PRIVATE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    _WIN32_WINNT=0x0A00
)
add_test(NAME extendo-host-tests COMMAND extendo-host-tests)
