# PipeLang publisher installer

The installer runs independently of the downloaded workflow. The two consumers
trust its absolute path and digest, an independently pinned SDK manifest
digest and a reviewed release lock. Never take the installer pin from the
archive it verifies.

## Build and qualify locally

Use the same [build workflow](../../README.md) and provider descriptor as the
publishers. The provider must include `create_output`, `write_output` and
`finish_output`, together with the physical filesystem operations in
`stage-transfer.sh` from the matching PipeLang build. Build the installer
with `PUBLISHER_PROJECT` set to this directory, `PUBLISHER_SOURCE=Installer.pipe` and
`PUBLISHER_ENTRY=DockPipe.Install.Installer.Run`. For the test executable,
copy the same `src` and [InstallerContract.pipe](tests/InstallerContract.pipe)
into a fresh project's `src` and use `InstallerContract.pipe` and
`DockPipe.Install.InstallerContract.Run`.

Run [the candidate workflow](../../../package-r2bulk-release/pipelang.yml)
from the package repository with the pinned DockPipe CLI. It needs the
following independently verified build inputs.

| Path | Pin |
| --- | --- |
| `PIPELANG_SDK_PREFIX` | `PIPELANG_SDK_MANIFEST_SHA256` |
| `DOCKPIPE_INSTALLER_BIN` | `DOCKPIPE_INSTALLER_SHA256` |
| `INSTALLER_TEST_BIN` | `INSTALLER_TEST_SHA256` |
| `R2_BULK_TEST_BIN` | `R2_BULK_TEST_SHA256` |
| `R2_BULK_BIN` | `R2_BULK_SHA256` |
| `RUNTIME_PUBLISHER_BIN` | `RUNTIME_PUBLISHER_SHA256` |
| `STORE_PUBLISHER_BIN` | `STORE_PUBLISHER_SHA256` |
| `RUNTIME_PUBLISHER_SOURCE` | `RUNTIME_PUBLISHER_SOURCE_SHA256` |
| Store publisher source in this checkout | `STORE_PUBLISHER_SOURCE_SHA256` |

The candidate workflow selects Bash on Linux x64, macOS ARM64 and Windows
x64. Use Git Bash on Windows. Each candidate contains the two publishers, bulk worker,
SDK data helper, SDK inventory, workflow descriptor and generated dependency
lock. Packing uses a private copy of the inputs and reopens the finished
archive before exposing the candidate lock. The test exercises a fresh install,
offline reuse, changed receipts, extra files, modified executables and
loss of execute permission.

## Install

Both consumer `pipelang.yml` workflows take the installer and SDK pins above.
Point `DOCKPIPE_INSTALL_CACHE` at the candidate's `cache`, set
`DOCKPIPE_INSTALL_LOCK` to the candidate's absolute `r2bulk.lock.json` and
supply its reviewed `DOCKPIPE_INSTALL_LOCK_SHA256`. Without these overrides,
the store workflow uses `release/r2bulk-candidates/0.2.2/<target>.lock.json`.
The Linux runtime workflow uses `release/r2bulk.lock.json`.
The default mode is `offline`. Set `DOCKPIPE_INSTALL_MODE=online` only for a
published production release.
Staging requires the cache prepared from its channel and offline installation.
The 0.2.2 release URL includes the target after the version so each target gets
a distinct manifest.
The schema 1 release keeps its original URL.

For a standalone build run `Installer pack INPUT OUTPUT 0.2.2` with an absent
output path. Stage `runtime/Publisher.pipe` and `store/Publisher.pipe` under
the input root. Its `workflows/dockpipe.cloudflare.r2bulk` directory must
contain `config.yml`, `package.yml`, `sdk-manifest.json` and the four tools
under `bin` named `bulk`, `runtime`, `store` and `pipelang-data`. Append
`.exe` on Windows. Include `tests/run.yml` from the 0.2.2 package. Verify the inputs independently before packing. Use
absolute physical paths with forward slashes and a separate output per host.
Each workflow uses the installer and archive for the current host.

Select a fresh project with the declared `.toolchains/r2bulk/packages`
store. Conflicting installations fail closed. Preserve the old directory for
rollback. The installer will neither update a conflicting tree nor repair a
changed cache entry. No provider credentials are needed for installation.

The standalone form accepts six arguments and an optional lock and hash pair.

```sh
PIPELANG_APPLICATION_STEPS=33554432 "$DOCKPIPE_INSTALLER_BIN" \
  "$project" "$cache" offline verify "$PIPELANG_SDK_MANIFEST_SHA256" - \
  "$DOCKPIPE_INSTALL_LOCK" "$DOCKPIPE_INSTALL_LOCK_SHA256"
```

The `runtime` and `store` roles require schema 2 and a private outputs path
in place of the dash. They verify the consumer source before returning tool
paths and pins. Treat these outputs as data. Check the returned digest
against the executable before running it. Never execute the outputs file
as a script. Schema 1 supports only verification and materialization of the
original archive in a separate project. It never launches its scripts, creates
a virtual environment or authorizes a native publisher. Its old receipt
format can require a fresh project.

## Guarantees and current limits

- PipeServe performs bounded, unauthenticated HTTPS GETs with the Debian CA
  bundle on Linux. On macOS and Windows supply trusted public roots in
  `release/public-ca.pem` under the project root, up to 256 KiB. Offline
  installs need no certificates. Each redirect is checked separately, with
  at most three redirects to GitHub and its two allowed asset hosts. No authorization headers,
  cookies, proxies or external download client are involved.
- Linux uses GNU tar with a clean environment and needs `/usr/bin/getent`.
  Windows and macOS use the system BSD tar.
  The archive and expanded data are each bounded at 64 MiB, individual
  members at 16 MiB and the listing at 4,096 members. The typed JSON manifest
  is limited to 1 MiB by the current SDK buffer contract. The old maximum
  was 2 MiB. Names outside the supported portable path alphabet are refused.
- Every install checks the manifest and archive hashes, package version,
  declared store, regular-file inventory, receipt and dependency lock. Native
  tools must match the host executable format and architecture. The data
  helper must match the SDK inventory. The installer does not establish source provenance for an
  unreviewed build. Keep the release admission and signing checks in force.
- This workflow creates local candidates only. Both native consumers require
  reviewed schema-2 pins and the matching release assets.
