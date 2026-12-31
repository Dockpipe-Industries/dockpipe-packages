# SDK release dry run

`sdk-publish` creates local NuGet and npm candidates and checks that each can
be installed. **Dry run is the only mode.** The workflow has no credential
inputs, upload commands, signing, tagging or release steps. A successful check
does not grant publication approval.

## Try a release

Use a Linux host with Bash, Python 3.10+ and a trusted toolchain on `PATH`.
NuGet requires the .NET 8 SDK and its installed reference packs. For npm
targets, install Node, npm and every selected package manager in advance.
Use standalone Yarn Classic and pnpm executables when selecting those clients.
Corepack downloads are disabled. Use the repository's pinned absolute
`DOCKPIPE_BIN`.

Put a [schema 1 manifest](schemas/sdk-release-v1.schema.json) in the project's
source root as `sdk-release.json`. The [TestPipe example](examples/testpipe.json)
expects the C# sources, a built TypeScript distribution and its installed
dependencies. Prepare those trusted inputs separately. Keep each selected SDK
source under the project root.

From this catalog checkout, set `SDK_ROOT` to the absolute project root.
Compile the workflow into that project's local store, then run it there.

```sh
"$DOCKPIPE_BIN" package compile workflows --workdir "$SDK_ROOT" \
  --from "$PWD/packages/sdk-publish" --force
(
  cd "$SDK_ROOT"
  "$DOCKPIPE_BIN" --no-vault --no-op-inject --no-compile-deps \
    --package sdk-publish --workflow dry-run --
)
```

Use `--var SDK_RELEASE_MANIFEST=release/candidate.json` before the final
`--` for another source-relative manifest. Paths within the manifest always
start at the source root. The command prints the path to `report.json`
under a fresh workflow artifact directory. A failed check leaves no candidate
bundle for that run.

## What gets checked

One stable `major.minor.patch` version applies to all targets. Select 1–16
unique package identities and up to 128 explicit files per target. Each input
must be a nonempty regular file no larger than 16 MiB. The workflow rejects
links, traversal, duplicate fields, unknown targets and undeclared settings.
The report records the version, names, intended registry labels, successful
install clients, filenames, byte counts, SHA-256 hashes and private flags.
It always records `mode: dry-run` and `published: false`.

| Target | Local candidate | Offline installation check |
| --- | --- | --- |
| `nuget` | A `.nupkg` for net8.0 compiled from the selected C# files | Restore the exact version from a temporary local feed, build a consumer and compare its DLL bytes with the archive |
| `npm` | A single `.tgz` for JS and TypeScript consumers | Install the same archive with each selected client and compare its metadata and selected files byte for byte |

**NuGet** uses an isolated generated SDK project with nullable annotations,
implicit usings and unsafe code enabled. Select top-level `.cs` files.
Upstream project targets, external package references and native libraries are
excluded. Use `name` for the NuGet ID and optional `scope` for the assembly and
root namespace. Without a scope they default to the package name. The example
restores `DockPipe.TestPipe` from the local feed and checks `TestPipe.dll`.
The intended destination is `nuget.org`.

**npm** requires ESM `package.json` metadata with a matching name and version,
an `exports.import` path and optionally `exports.types`. Select the corresponding
`.js` and `.d.ts` files under `dist/`. The packer preserves `private`, engines
and direct dependency declarations, omits scripts and rejects `publishConfig`.
The intended destination is `registry.npmjs.org`. A private candidate remains
private. Yarn and pnpm consume the npm archive. Set `consumers` to `["npm"]`
or add `"yarn"` and `"pnpm"` as needed.

Exact direct dependency versions must already exist in local `node_modules`.
Only dependencies without further required or peer dependencies are supported.
Optional platform binaries are omitted for the install check. Yarn Classic
resolves optional packages even when installation is disabled, so the Yarn
check strips optional dependencies from disposable dependency metadata.
The original dependency tree and SDK archive stay unchanged.

The workflow runs only local pack, restore, build and install commands with
fresh configuration, isolated caches, a two-minute per-command limit, offline
JS clients and disabled lifecycle scripts. Use trusted tools and reviewed
inputs. Run native runtime and application tests separately with the required
runtime libraries. Other registries, prerelease versions, signed artifacts,
Windows and macOS hosts are outside this version's qualification.

## Validation

Run the package hook from the catalog root. It requires .NET 8 and npm.
To include both alternate clients, set `SDK_TEST_NPM_CLIENTS=npm,yarn,pnpm`
in the environment.

```sh
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only sdk-publish
```

The hook builds a separate arithmetic fixture, tests offline installs and
checks that delivery switches, live commands, malformed releases, package
scripts and mismatched inputs cannot change the release path.
