# PipeBrowser

Shared Qt WebEngine browser SDK for Dockpipe and Spatial-Web. Requires Qt 6.10.3
for native builds and a C++17 compiler. No spatial engine or Dockpipe application
library is linked.

```cmake
find_package(PipeBrowser 0.2.0 EXACT CONFIG REQUIRED)
target_link_libraries(my_host PRIVATE PipeBrowser::Browser)
```

Point CMAKE_PREFIX_PATH at the verified installed SDK and its matching Qt kit.
The separately qualified KDE profile uses PipeBrowserFlatpak. Both retain the
SpatialWeb/Browser headers and original library filenames for compatibility.
See [host integration](docs/browser-extraction.md) and [validation](workflows/README.md).
