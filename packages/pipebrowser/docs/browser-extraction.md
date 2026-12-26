# PipeBrowser host integration

The initial browser implementation and regression tests come from
[Spatial-Web PR 27](https://github.com/Dockpipe-Industries/Spatial-Web/pull/27).
The extraction manifest records the import revision. Subsequent browser changes
belong here. The spatial scene and projection remain the host's responsibility.

Consume the installed SDK as shown in the [README](../README.md). Include
`<SpatialWeb/Browser/BrowserWidget.h>` and provide host services through
`BrowserHostServices`. The existing C++ namespace, header paths, library filenames
and legacy CMake exports remain available for existing hosts. An application
should select a single SDK provider and link one copy of the browser.

## Using the browser

- A click can open a sign-in tab, including one that starts blank and navigates
  later. The new tab shares its opener's profile. A script can close its own
  child tab. Unsolicited popups remain blocked.
- F12, Ctrl+Shift+I or **Developer tools** opens an inspector below the page.
  Drag the divider to resize it. **Undock** opens a separate window and **Dock**
  returns it to the inspected tab. The host's page configuration still applies.
- Open **Extensions → Browse Chrome Web Store** or navigate to a listing.
  Use **Add to browser** above the page and review the requested permissions.
  Opening the manager alone starts no download. Extension compatibility depends
  on the Qt WebEngine build and supported Chromium APIs.

## Restricted profiles

In a persistent restricted context, **Extensions** offers **Review and trust**
for enabled local extensions. No extension is selected initially. The native
prompt shows the context identifier, package identity and permissions.
Choose **Revoke trust** to disable and unload a package here without changing
local enablement. Temporary restricted profiles have no grant store.

Hosts must give each distinct authority its own private storage and context ID.
Dockpipe scopes these by panel, node and pairing fingerprint. The SDK keeps
approvals in `extension-grants.json` beside the session metadata. Each grant
covers one installation and a digest of the private copy's file paths and
contents. On restart the browser rebuilds the copy and drops mismatched grants.
Local removal or disablement withdraws access through catalog notifications
with a five-second polling fallback. Replacing a package requires fresh review.
Each context can retain eight copies of at most 64 MiB each. The host remains
responsible for routing, network authorization and terminating the context
when connectivity or authorization is lost.

The installed CMake package pins the exact Qt version used to build the SDK.
Distribute matching Qt/WebEngine/Chromium runtime components and attribution through
the consumer's normal release process. The inherited source license is Apache-2.0;
Qt/WebEngine licensing remains artifact-specific and is not changed here.
