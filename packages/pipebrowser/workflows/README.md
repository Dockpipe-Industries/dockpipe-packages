# Qualifying PipeBrowser

From the dockpipe-packages repository root, set DOCKPIPE_BIN to the absolute
path of the CLI verified against dockpipe.lock.json. Select the matching Qt
kit in CMAKE_PREFIX_PATH. Run the following commands in order.

```sh
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only pipebrowser
"$DOCKPIPE_BIN" --workflow-file packages/pipebrowser/workflows/check/config.yml
"$DOCKPIPE_BIN" --workflow-file packages/pipebrowser/workflows/test/config.yml
```

Package tests exercise release guards. The check workflow validates workflow
definitions. The test workflow builds the native library, runs the browser
suites, installs to the workflow artifact directory and runs a standalone
consumer. Use the build workflow for an install without the test suites.

The browser-sdk workflow qualifies platform archives. The flatpak-browser-sdk
workflow uses the sdk.flatpak profile for the locked KDE runtime on Linux x86_64.
Keep the two ABI profiles separate. Pull requests produce review artifacts.
Publishing requires a separate manual run on dev with publish enabled.
Consumers must verify the release identity, provenance and archive digest
before pinning a new SDK. Local build outputs are for development only.
