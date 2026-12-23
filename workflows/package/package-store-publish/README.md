# package-store-publish

## Signed bootstrap

Set `DOCKPIPE_RELEASE_CHANNEL` before preparation and native installation.
`staging` selects `staging-public.pem` and the target tag suffixed with
`-staging`. `production` and Dockpipe's `stable` select `production-public.pem`
and the original target tag. Keep both distinct public keys under
`release/r2bulk-candidates/0.2.2/` identical across the two repositories.
Staging fills a new digest-checked cache from its own tag and installs
offline using the same immutable lock. Neither channel retries another key.
The installer must have its signed `SHA256SUMS` and `SHA256SUMS.sig`
beside it. For offline preparation point `R2_BULK_INPUTS_DIR` at the
signed release assets and supply the matching digest-addressed cache.
Supply the target lock and digest for direct execution. The target's
signed inputs and lock must match the checkout before the installer runs.
The installer enforces that lock's manifest and archive digests and
verifies the SDK and native tools. No credentials or key downloads are
needed for signature verification. For direct staging installs, set
`DOCKPIPE_INSTALL_MODE=offline` and supply the prepared cache. The
[native signature contract](../package-r2bulk-release/tests/signatures.yml)
checks channel separation before installation.

## Local PipeLang workflow

Use [trusted.yml](trusted.yml) with a local CLI supporting `trusted_executable`.
Supply physical absolute
paths with forward slashes. The publisher holds an exclusive lease in the
selected publication directory for the full release command. The
DockPipe Packages build guide at `workflows/package/build-publisher/README.md`
lists the required absolute paths and pins. Its `assets/installer/README.md`
documents the shared PipeLang installer. Use a separately pinned installer
and SDK manifest. For a signed release set `DOCKPIPE_INSTALL_CACHE`,
`DOCKPIPE_INSTALL_LOCK` and `DOCKPIPE_INSTALL_LOCK_SHA256`. Installation
defaults to offline and refuses the legacy schema for execution. Select
`DockPipe.Store.Publisher.Run` and the matching bulk executable.
Build and sign the store separately first. Set `RELEASE_ARTIFACTS_DIR`
to its repository-relative directory.
The workflow starts in dry-run mode. Only set `R2_PUBLISH_DRY_RUN=0` for an
authorized transfer. Use a unique `PUBLICATION_ID` to resume the same plan.
Omit it for a fresh private output directory. A changed plan requires a
different directory.
## Build and publish

The local [workflow](trusted-build.yml) builds the store before invoking
the native publisher. Use `trusted.yml` directly for a prepared, signed
artifact directory. Follow [the candidate guide](../package-r2bulk-release/README.md)
to prepare the store role. The installer verifies the checkout source.
The metadata phase rechecks the plan, receipts and source files before
writing the catalog and signature sidecars.

Select a pinned absolute DockPipe CLI, bucket, HTTPS endpoint and prefix.
The build workflow also accepts `AWS_ENDPOINT_URL_S3` or a Cloudflare
account ID. Set `PACKAGE_RELEASE_SKIP_UPLOAD=1` to keep the build and
skip publication.

For authorized transfers provide a private `R2_PROFILE` or select a
1Password environment with bucket-scoped service credentials. The build
workflow uses PipeLang.Storage.S3 to encode a private temporary profile and removes it on
exit. Supply `R2_AUTHORITY_FILE` on hosts without the Debian CA bundle.
The standalone native workflow expects an existing profile for transfers.

The candidate suite exercises flag handling, UTF-8 names, compound
extensions, receipt validation, changed inputs and metadata ordering.
The historical 0.1.1 lock cannot authorize native execution.

### Trusted PipeLang verifier

Provision a separate verifier from the reviewed producer sources before
using either publisher. Select `Bootstrap.pipe` and
`DockPipe.Install.Bootstrap.Run` in the build-publisher workflow, with
the same source project and pinned SDK inputs as the release producer.
Set `R2BULK_VERIFIER_BIN` to its absolute executable path and
`R2BULK_VERIFIER_SHA256` to the independently reviewed build digest.
Keep both outside the incoming release. Never compute the trusted digest
from an executable supplied by the release being checked.

The host checks that digest before invoking the verifier. PipeLang selects
the channel key, rejects duplicate keys, verifies a bounded signature and
inventory snapshot, checks the literal ordered asset names, and matches
the installer, optional suite, target inputs and lock against signed hashes.
The installer runs only after those checks succeed.

Use the controller-capable build of Bootstrap with the release tools provider
(`PIPELANG_TRANSFER_RELEASE_TOOLS=1` during provider staging). The original
verification-only executable cannot run these workflow steps. The host
authenticates Bootstrap against its independent pin before each invocation.
PipeLang selects the channel, creates a private temporary profile when needed,
checks the signed installer and lock, and launches the verified publisher.
Use the workflow YAML directly for local and hosted runs.

The [native preparation workflow](../package-r2bulk-release/prepare-store.yml)
uses signed 0.2.2 assets. Keep `config.yml` and `pipelang.yml` available for
the existing hosted CLI until it can execute the trusted step. Local tests
use a compatible CLI and a fresh project. Leave `R2_PUBLISH_DRY_RUN=1`.
