# Offline SDK release preparation

Use Linux x64 with the [PipeLang publishing libraries](https://github.com/Dockpipe-Industries/pipelang-packages/pull/21).
Build the driver from a reviewed revision using its standalone CI job, or
extract its verified Linux artifact. Set PUBLISHING_BIN to the absolute
executable and PUBLISHING_SHA256 to its independently trusted lowercase
SHA-256. The checksum inside the artifact alone cannot establish trust.
Use the packages from this same catalog revision. No registry installation
of an unpublished library is required.

Install sdk-publish and the desired maintainer packages together. Run from
the product root with a project-relative manifest. Supply trusted tools
via PUBLISHING_TOOLS (defaults to PATH), SDK_NATIVE_PREFIX for native headers
and libraries, and PIPELANG_BIN for unsigned PipeLang packaging. These host
steps execute local tools and consumer code. Use isolated offline workers
with no credentials. DockPipe host steps do not enforce container networking.

```sh
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow dry-run --var SDK_RELEASE_MANIFEST=sdk-release.json --
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow registry-check --var SDK_RELEASE_MANIFEST=registries.json --
"$DOCKPIPE_BIN" --no-vault --no-op-inject --workflow nuget.create --var PUBLISHING_MANIFEST=nuget.json --
```

Copy [an example](examples) into the product checkout. The TestPipe examples
use its SDK branch, including sdk/csharp/TestPipe. Use [schema 1](schemas)
for a release, maintainer request or publisher inventory. Select create with
empty previous, or update with the prior stable version and a strictly newer
target. The workflow name must match the request. For example, change action
to update, previous to 1.0.0 and version to 1.0.1 before running nuget.update.
Never reuse release versions. Validate ownership and history separately.

Inspect the printed release directory only on success. Review plan.json,
review.json and generated metadata before taking any manual steps.
Dry runs write report.json with archive names, sizes, SHA-256, checks,
destinations and links to readiness reports. Resolve each filename and readiness path
relative to report.json. Each target has its own directory so identical archive
names can coexist. Registry checks produce
registry-review.json. The inventory records operator-supplied expectations
and observations. Refresh them before relying on any finding. The driver
does not authenticate, query accounts, upload files or push tags.

## TestPipe coverage

* testpipe.json covers DockPipe.TestPipe using .NET 8 and @dockpipe/testpipe
  with npm, Yarn and pnpm. TestPipe.dll and the TestPipe namespace remain
  unchanged. Central NuGet trust requires the Dockpipe-Industries/dockpipe
  release job. A TestPipe workflow alone cannot use it. npm bootstrap,
  private metadata and repository alignment need review.
* full.json adds Git, Swift 5.7+, Composer with PHP 8.1+ and FFI, LuaRocks
  with Lua 5.4, R with build tools, Python, RubyGems and Bash. The SwiftPM
  and Composer bundles contain root manifests and local 1.0.0 tags. Clone
  each bundle to a fresh bare repository and resolve the exact version from
  a clean client. Provide include and lib from the native SDK for Swift.
  Enable FFI and require vendor/autoload.php for PHP. The proposed
  dockpipe/testpipe-sdk vendor needs confirmation. No remote tags are made.
* Install the matching native runtime separately. Lua, R and Bash currently
  need the Python bridge and native library. R checks omit the PDF manual.
  Review named maintainer requirements before CRAN submission. LuaRocks
  upload authority is outstanding. Pending PyPI and RubyGems publishers
  still require matching workflows and environments.
* language.json packs an unsigned PipeLang SDK separately. Split large
  manifests if the compiler's evaluation budget is exceeded.
* Cargo, Go, Maven, Pub, Conan and Vcpkg workflows prepare metadata or
  upstream proposals. They do not produce aggregate install receipts.
  Check the Cargo publish flag, Go module tag, Maven signing authority,
  Dart source availability and C++ archive hashes before proceeding.

## Repeat the checks

Compare create and update results with direct Publishing.Driver calls for
each package. Run full.json and language.json and rehash each artifact.
An incorrect driver digest, unknown publish field, missing source, duplicate
target, invalid version or mismatched workflow must fail without a release.
The trusted driver CI exercises manifest rejection and unsigned packaging.
