cmake_minimum_required(VERSION 3.21)
project(PipeBrowser VERSION 0.2.0 LANGUAGES CXX)

set(browser_abi_version 0.2)

include(GNUInstallDirs)
include(CMakePackageConfigHelpers)
include(GenerateExportHeader)
include(CTest)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_AUTOMOC ON)
set(SPATIAL_WEB_ABI_PROFILE "native" CACHE STRING "Qualified Browser binary ABI profile")
set_property(CACHE SPATIAL_WEB_ABI_PROFILE PROPERTY STRINGS native flatpak-kde-6.10)
if(SPATIAL_WEB_ABI_PROFILE STREQUAL "native")
    find_package(Qt6 6.10.3 EXACT REQUIRED COMPONENTS Widgets WebEngineWidgets PrintSupport Network)
    set(browser_package SpatialWebBrowser)
    set(pipebrowser_package PipeBrowser)
elseif(SPATIAL_WEB_ABI_PROFILE STREQUAL "flatpak-kde-6.10")
    if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux" OR NOT CMAKE_SYSTEM_PROCESSOR MATCHES "^(x86_64|amd64)$")
        message(FATAL_ERROR "The qualified Flatpak Browser profile is Linux x86_64 only")
    endif()
    foreach(component IN ITEMS Core Gui Widgets Network PrintSupport)
        find_package(Qt6${component} 6.10.3 EXACT REQUIRED CONFIG)
    endforeach()
    foreach(component IN ITEMS WebEngineCore WebEngineWidgets)
        find_package(Qt6${component} 6.10.2 EXACT REQUIRED CONFIG)
    endforeach()
    set(browser_package SpatialWebFlatpakBrowser)
    set(pipebrowser_package PipeBrowserFlatpak)
else()
    message(FATAL_ERROR "Unknown PipeBrowser ABI profile: ${SPATIAL_WEB_ABI_PROFILE}")
endif()

set(browser_headers
    BrowserWidget BrowserTabBar BrowserRuntime BrowserPreferences BrowserLinkRouter
    BrowserSettingsDialog BrowserExtensionPackage BrowserExtensionCrx BrowserExtensionStore
    BrowserDownloads BrowserAnnotationDialog BrowserExtensionsDialog BrowserHostServices)
set(browser_sources
    BrowserWidget.cpp BrowserDevToolsPanel.cpp BrowserWidgetTools.cpp BrowserWidgetPermissions.cpp BrowserTabBar.cpp
    BrowserRuntime.cpp BrowserPreferences.cpp BrowserLinkRouter.cpp BrowserSettingsDialog.cpp
    BrowserExtensionPackage.cpp BrowserExtensionCrx.cpp BrowserExtensionStore.cpp BrowserContextExtensions.cpp
    BrowserDownloads.cpp BrowserAnnotationDialog.cpp BrowserExtensionsDialog.cpp BrowserHostServices.cpp)
list(TRANSFORM browser_sources PREPEND browser/src/)
set(public_headers)
foreach(header IN LISTS browser_headers)
    list(APPEND public_headers "browser/include/SpatialWeb/Browser/${header}.h")
endforeach()
add_library(SpatialWebBrowser SHARED ${browser_sources} ${public_headers})
add_library(SpatialWeb::Browser ALIAS SpatialWebBrowser)
set_target_properties(SpatialWebBrowser PROPERTIES VERSION ${PROJECT_VERSION} SOVERSION ${browser_abi_version}
    EXPORT_NAME Browser CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN YES)
if(WIN32)
    set_target_properties(SpatialWebBrowser PROPERTIES OUTPUT_NAME "SpatialWebBrowser-${browser_abi_version}")
endif()
generate_export_header(SpatialWebBrowser BASE_NAME SPATIAL_WEB_BROWSER
    EXPORT_FILE_NAME "${CMAKE_CURRENT_BINARY_DIR}/include/SpatialWeb/Browser/SpatialWebBrowserExport.h")
target_include_directories(SpatialWebBrowser PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/browser/include>
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/browser/include/SpatialWeb/Browser>
    $<BUILD_INTERFACE:${CMAKE_CURRENT_BINARY_DIR}/include/SpatialWeb/Browser>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}/SpatialWeb/Browser>)
target_link_libraries(SpatialWebBrowser PUBLIC Qt6::Widgets Qt6::WebEngineWidgets Qt6::PrintSupport Qt6::Network)
# Private proof input only: consumers/package deployers own the matching Qt runtime.
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/qt-runtime-directory.txt"
    CONTENT "$<TARGET_FILE_DIR:Qt6::Core>")

install(TARGETS SpatialWebBrowser EXPORT SpatialWebBrowserTargets
    LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
    RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR}
    ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR})
install(FILES ${public_headers}
    "${CMAKE_CURRENT_BINARY_DIR}/include/SpatialWeb/Browser/SpatialWebBrowserExport.h"
    DESTINATION ${CMAKE_INSTALL_INCLUDEDIR}/SpatialWeb/Browser)
install(EXPORT SpatialWebBrowserTargets NAMESPACE SpatialWeb::
    FILE ${browser_package}Targets.cmake
    DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/${browser_package})
configure_package_config_file(cmake/${browser_package}Config.cmake.in
    "${CMAKE_CURRENT_BINARY_DIR}/${browser_package}Config.cmake"
    INSTALL_DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/${browser_package})
write_basic_package_version_file("${CMAKE_CURRENT_BINARY_DIR}/${browser_package}ConfigVersion.cmake"
    VERSION ${PROJECT_VERSION} COMPATIBILITY ExactVersion)
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/${browser_package}Config.cmake"
    "${CMAKE_CURRENT_BINARY_DIR}/${browser_package}ConfigVersion.cmake"
    DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/${browser_package})
install(FILES LICENSE NOTICE extraction-provenance.json docs/browser-extraction.md
    DESTINATION ${CMAKE_INSTALL_DATADIR}/SpatialWebBrowser)

set(config_dir "${CMAKE_INSTALL_LIBDIR}/cmake/${pipebrowser_package}")
# Export a real imported target. Older CMake try_compile projects cannot
# resolve aliases of imported libraries during consumer feature probes.
install(EXPORT SpatialWebBrowserTargets NAMESPACE PipeBrowser::
    FILE ${pipebrowser_package}Targets.cmake
    DESTINATION "${config_dir}")
configure_package_config_file(cmake/PipeBrowserConfig.cmake.in
    "${CMAKE_CURRENT_BINARY_DIR}/${pipebrowser_package}Config.cmake"
    INSTALL_DESTINATION "${config_dir}")
write_basic_package_version_file("${CMAKE_CURRENT_BINARY_DIR}/${pipebrowser_package}ConfigVersion.cmake"
    VERSION ${PROJECT_VERSION} COMPATIBILITY ExactVersion)
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/${pipebrowser_package}Config.cmake"
    "${CMAKE_CURRENT_BINARY_DIR}/${pipebrowser_package}ConfigVersion.cmake"
    DESTINATION "${config_dir}")

if(BUILD_TESTING)
    if(SPATIAL_WEB_ABI_PROFILE STREQUAL "flatpak-kde-6.10")
        find_package(Qt6Test 6.10.3 EXACT REQUIRED CONFIG)
        add_executable(FlatpakBrowserRuntimeTest tests/FlatpakBrowserRuntimeTest.cpp)
        target_link_libraries(FlatpakBrowserRuntimeTest PRIVATE SpatialWeb::Browser)
    else()
        find_package(Qt6 REQUIRED COMPONENTS Test)
    endif()
    foreach(test IN ITEMS Browser BrowserExtensionCrx BrowserExtensionPackage BrowserExtensionStore BrowserHostServices
            BrowserSession BrowserSessionNavigation BrowserTrust BrowserDevTools BrowserPopup)
        add_executable(${test}Test tests/${test}Test.cpp)
        target_link_libraries(${test}Test PRIVATE SpatialWeb::Browser Qt6::Test)
        add_test(NAME ${test} COMMAND ${test}Test)
        set_tests_properties(${test} PROPERTIES TIMEOUT 90 ENVIRONMENT
            "QT_QPA_PLATFORM=offscreen;QT_QUICK_BACKEND=software;QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu")
    endforeach()
    target_compile_definitions(BrowserTrustTest PRIVATE
        BROWSER_TRUST_FIXTURE="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/trust/test-ca.pem")
endif()
