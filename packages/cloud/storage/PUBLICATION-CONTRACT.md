# R2 workflow package dependencies

`cloud.storage` is an authoring family, not an installable store package. Its
legacy `resolvers/r2/` directory groups workflows and does not define an `r2`
resolver profile. Likewise `secrets` is a family; consumers install its actual
`onepassword` resolver when they need that provider.

The R2 publication implementation already belongs to the independently published
`dorkpipe` resolver. Workflows use its actual logical export,
`scripts/dorkpipe/r2-publish.sh`. They do not require a phantom `dockpipe` or `r2`
resolver, and this catalog does not duplicate that implementation. Generic
`dockpipe sdk` and `dockpipe scope` calls use the selected CLI/runtime contract,
not an optional resolver named `dockpipe`.

The complete default-mode dependency graph is:

| Installable unit | Required units |
| --- | --- |
| `secretstore-r2-publish-test` 0.6.2 | `onepassword`, `dorkpipe`, `dockpipe.cloudflare.r2infra` |
| `dockpipe.cloudflare.r2infra` 0.6.4 | `dockpipe.terraform.core` 0.6.3 |
| `dockpipe.cloudflare.r2upload` 0.6.4 | `dorkpipe` (Terraform remains explicitly skipped by this upload-only workflow) |

The three repaired default-mode workflow artifacts must be delivered together by
one verified candidate: secretstore 0.6.2, R2 infrastructure 0.6.4 and Terraform
0.6.3. Name-only dependency metadata is not a substitute for the candidate's
exact artifact/version/hash admission. The old Terraform 0.6.2 helper can swallow
failed commands because Bash ignores `set -e` inside an OR-list's guarded subshell.
Version 0.6.3 deliberately propagates required command failures before later
operations. No historical archive or public pin is overwritten.

For the compatibility proof, the existing pinned DorkPipe input was read back at:

- URL: `https://packages.staging.dockpipe.com/packages/standalone/dorkpipe/candidates/0.6.5-staging.cc31cf0aa848/dorkpipe-packages-0.6.5-linux-amd64.tar.gz`
- Archive: 19,418,995 bytes, SHA256 `e00a93057b3e1afedfd13d01c951f16c261ddbd4ea677584ff34b347d5140955`.
- Manifest SHA256: `464aec661eed0eea756599d08a6e98a4261fffe7d53a5c2aff28fb38d74c2438`.
- Selected `dorkpipe` 0.6.5 resolver: 19,245,748 bytes, SHA256 `6d063a887c3ed27864b24b55de5baff778e249153a7467fbc1d6902bb989c2ae`.
- Exported R2 helper: 8,468 bytes, SHA256 `969067f0aa827fb80dfb5d6d5f819ab253d7106a1009d8275e037c788aad5b5b`.

The baseline's real `onepassword` 0.6.1 artifact is 1,238,747 bytes, SHA256
`6787c453852dba13b6c983f6f1928d3de931bd537c4087ff66c195c0649d86d3`.
These are explicit independently owned inputs, not source fallbacks or family
aliases. Acquisition and immutable publication belong to the candidate producer.
The existing separately pinned compiled runtime-core bootstrap remains required.

## Nonpublishing checks

Select an absolute public CLI in `DOCKPIPE_BIN`. Select a task-private
`DOCKPIPE_GLOBAL_ROOT` populated with the exact declared public resolver/core
inputs and the three freshly compiled repair workflows. Then run:

```sh
python3 -B -m unittest discover -s packages/cloud/storage/tests -v
python3 -B -m unittest discover -s packages/terraform/resolvers/terraform-core/tests -v
```

The first suite executes real source and installed workflows in isolated workspaces
and resolves the actual published helper. Its `op`, Wrangler and Terraform
executables are nonsecret fixtures: it checks environment-output merging, both
upload-only and default Terraform branches, cleanup, and provider failure
propagation without network or provider changes. The second suite checks required
Terraform operations, workspace fallback and failed-directory handling even when
the caller suppresses Bash errexit. These are Linux compatibility checks; they do
not claim real Cloudflare provisioning, credentials, Flatpak installation, native
Windows/macOS execution or native VM package qualification.

The source-only overlay preserves all unrelated baseline archives byte-for-byte.
The public 0.6.25 compiler refreshes tar member timestamps, so recompiling an
unchanged source payload can change its archive SHA. A payload comparison is
useful diagnostic evidence; it never authorizes replacement of an existing
immutable filename. A complete rebuilt native catalog still requires its own
native producer, dependency closure and installed acceptance gates.

## Explicit immutable-object bulk workflow

The separate `dockpipe.cloudflare.r2bulk` 0.2.4 candidate uses PipeLang.Storage.S3
and its own loopback test suite. The local consumer workflows use schema 2.
See [the bulk workflow contract](resolvers/r2/dockpipe.cloudflare.r2bulk/README.md)
for immutable source/key mappings, bounded workers, durable resume, trusted remote
receipts and completion-marker ordering. Its SHA256/ETag and HEAD checks do not
claim a full download or reconstruction test. Source validation and local archive
compilation do not authorize package publication or invent a released consumer pin.

The local `package-r2bulk-release/pipelang.yml` workflow tests installed
candidates. It has no publish step and advances no catalog or channel pointer.

### Channel signing for the 0.2.4 candidate

The [release producer](../../../workflows/package/package-r2bulk-release/README.md)
binds each signed inventory to its channel through the reviewed public key
and the release tag in the signed provenance. Staging uses the target tag
with a `-staging` suffix. Production retains the original tag. The runtime
calls production `stable`. Both channels retain the same immutable package
lock. Keep the channel public keys and verifier pins synchronized between
Dockpipe and Dockpipe Packages. Use the verified staging cache in offline mode.

Acceptance requires both channel dry runs, cross-channel rejection before
installer execution, and rejection of missing, mismatched or duplicate trust
roots. Run the [signature contract](../../../workflows/package/package-r2bulk-release/tests/signatures.yml)
once per channel. Point `R2_BULK_INPUTS_DIR` at its signed 0.2.4 assets and
set `DOCKPIPE_RELEASE_CHANNEL` to `staging` or `production`. Supply the pinned
native test, producer and verifier as described in the
[offline acceptance guide](../../../workflows/package/package-r2bulk-release/README.md#offline-acceptance).
Rehearse with disposable keys in an isolated checkout. A rehearsal cannot establish access
to either live signing Environment or qualify a public release.

Local Linux x64 rehearsal on 2026-12-18 used a test Environment adapter
and separate disposable P-256 keys. Each channel passed 45 cases with no
skips. Both consumers rejected the opposite channel during preparation
and installation. The hosted staging paths used local download fixtures.
No release was published.

On 2026-12-18 the same rehearsal ran on macOS ARM64 and Windows x64 for
both channels. Each run passed all 45 cases, three dry-run phases and three
skip phases without provider operations. Before installing either publisher,
the store and runtime workflows rejected the opposite channel. The official
pins also rejected both disposable signers. Matching test pins allowed
offline installation. These checks exercised the installation steps only.

Git for Windows OpenSSL emits CRLF when writing a public PEM. The signer
converts its derived public PEM to LF before comparing it byte for byte
with the reviewed pin. The signature contract tests this with a fresh key.
The reviewed files and signed checksum inventory stay unchanged.
