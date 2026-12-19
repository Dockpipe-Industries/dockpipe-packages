# Build the PipeLang publication tools

Run [the build workflow](config.yml) from DockPipe Packages once per tool on
Linux x64. Use an explicitly selected project directory and a fresh absolute
`PUBLISHER_OUTPUT`. The workflow emits `publisher` and reports the binary,
source and SDK data helper digests. No provider credentials are required.

| Project relative to its owning checkout | PUBLISHER_SOURCE | PUBLISHER_ENTRY |
| --- | --- | --- |
| DockPipe `workflows/publish/r2/assets/publisher` | Publisher.pipe | DockPipe.Runtime.Publisher.Run |
| DockPipe Packages `workflows/package/package-store-publish/assets/publisher` | Publisher.pipe | DockPipe.Store.Publisher.Run |
| DockPipe Packages `packages/cloud/storage/resolvers/r2/dockpipe.cloudflare.r2bulk/assets/uploader` | Bulk.pipe | DockPipe.R2.Bulk.Run |
| DockPipe Packages `packages/cloud/storage/resolvers/r2/dockpipe.cloudflare.r2bulk/tests/native` | Suite.pipe | DockPipe.BulkTests.Suite.Run |

Set `PUBLISHER_PROJECT` to the absolute project path. Supply the verified
`PIPELANG_SDK_PREFIX`, `PIPELANG_SDK_MANIFEST_SHA256`, `PIPELANG_LINK_SDK`,
`PIPELANG_LINK_SHA256`, `PIPELANG_LLC` and `PIPELANG_LINKER`. Use a matching
Linux x64 SDK with the installed package manager and OpenSSL transfer bindings.
Select LLVM `ld.lld` for `PIPELANG_LINKER`. Regenerate the provider descriptor
after updating platform bindings. The installer uses PipeServe and the
exclusive streaming file operations. Static Linux executables use the host's
`getent` for IPv4 name resolution.

Use a dedicated dependency project with exact registry versions of
`PipeServe.Client`, `PipeServe.Client.Native` and `PipeLang.Storage.S3`.
Declare the consuming project's SDK libraries in its JSON manifest.

```json
{
  "sdk_imports": {
    "libraries": ["PipeLang.Json", "PipeLang.Processes", "PipeLang.Packages",
                  "PipeLang.Tls", "PipeLang.Native", "PipeLang.Networking"]
  }
}
```

Use the installed CLI to generate and review the lock. Run
`pipelang package install --offline` after caching the signed releases.
Select its generated `.pipelang/references.json` as `PIPELANG_REFERENCES`
and the SDK TLS handoff's `provider/transfer-native.json` as
`PIPELANG_NATIVE_DEPENDENCIES`. Provide their independently verified
`PIPELANG_REFERENCES_SHA256` and `PIPELANG_NATIVE_DEPENDENCIES_SHA256`.

```bash
"$DOCKPIPE_BIN" --workdir "$PWD" --workflow-file "$PWD/workflows/package/build-publisher/config.yml" --
```

## Local workflow inputs

Follow the [installer guide](assets/installer/README.md) to build and qualify
a local candidate. Both publishers use the same verified installation.
The installer supplies the executable and source pins to the publication step.
Standalone bulk runs still take explicit `R2_BULK_BIN`, `PIPELANG_DATA_BIN`,
`R2_BULK_SHA256` and `PIPELANG_DATA_SHA256`. Keep these inputs independent of downloaded files.
The publication tools do not create or replace artifact signatures.

Set `R2_ENDPOINT_URL` and `R2_BUCKET`. Supply `R2_PROFILE` only for transfer.
Mount the environment's service profile privately outside source, release
and state directories. The profile fields are `endpoint`, `bucket`, `region`,
`authority_file`, `access_key` and `secret_key`. Never pass credential values
in workflow arguments. The profile must match the intended bucket and origin.

Use the local `pipelang.yml` workflows with this build. The 0.1.1 locks are retained for
historical verification only. The two native consumers require schema 2.

### Release controller tools

For Producer, Bootstrap and ReleaseContract, stage the PipeLang transfer
provider with `PIPELANG_TRANSFER_RELEASE_TOOLS=1`. Pin the resulting
`transfer-native.json` separately. The release tools use the SDK's private
directory, environment and OpenSSL P-256 bindings. Leave this option unset
when building the shipped installer, publishers and bulk uploader. Verify
the descriptor and archive hashes before use. The build workflow selects
the release project's own compiler budget for these entries.

Build the producer and verifier independently of the signed candidate.
Record the target-specific executable hashes before passing either tool to
a release workflow. Changing those tools does not change the signed assets.

### Native build host

The local build workflow starts a pre-provisioned PipeLang builder through
`trusted_executable`. Supply `PUBLISHER_BUILD_BIN` and its independently
reviewed `PUBLISHER_BUILD_SHA256`. Bootstrap the builder from the combined
producer and installer sources using the producer budget and the same
pinned SDK, references and provider. Select `PublisherBuild.pipe` and
`DockPipe.Install.PublisherBuild.Run`. For the signature test program
use the producer project, `SignatureContract.pipe` and
`DockPipe.Install.SignatureContract.Run`. The builder adds the test source.
Never trust a builder from the release being examined.
