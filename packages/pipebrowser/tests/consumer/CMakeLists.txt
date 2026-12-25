cmake_minimum_required(VERSION 3.21)
project(PipeBrowserInstalledConsumer LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 17)
set(SPATIAL_WEB_ABI_PROFILE "native" CACHE STRING "Installed Browser ABI profile")
if(SPATIAL_WEB_ABI_PROFILE STREQUAL "flatpak-kde-6.10")
    find_package(PipeBrowserFlatpak 0.2.0 EXACT REQUIRED CONFIG)
elseif(SPATIAL_WEB_ABI_PROFILE STREQUAL "native")
    find_package(PipeBrowser 0.2.0 EXACT REQUIRED CONFIG)
else()
    message(FATAL_ERROR "Unknown installed Browser ABI profile")
endif()
# Exercise the same imported-library probe that Dockpipe runs on Linux.
include(CheckCXXSourceCompiles)
set(CMAKE_REQUIRED_LIBRARIES PipeBrowser::Browser)
unset(PIPEBROWSER_CONTEXT_API CACHE)
check_cxx_source_compiles([[
    #include <SpatialWeb/Browser/BrowserWidget.h>
    int main()
    {
        BrowserSessionOptions options;
        options.allowExtensionInstallation = false;
        BrowserWidget widget(options);
        return widget.activeView() ? 0 : 1;
    }
]] PIPEBROWSER_CONTEXT_API)
if(NOT PIPEBROWSER_CONTEXT_API)
    message(FATAL_ERROR "The installed PipeBrowser target failed the host session probe")
endif()

add_executable(pipebrowser-consumer main.cpp)
target_link_libraries(pipebrowser-consumer PRIVATE PipeBrowser::Browser)
