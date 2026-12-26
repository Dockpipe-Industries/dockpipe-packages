# Focused R2 bulk workflow release

## Local native candidate

Use [pipelang.yml](pipelang.yml) and the [installer guide](../build-publisher/assets/installer/README.md)
to assemble and verify an unsigned 0.2.4 candidate for Linux x64, macOS ARM64 or Windows
x64. Use a local DockPipe build with `trusted_executable` on the target. The
workflow checks the SDK inventory, binary and source pins, then runs the
installer contract, extracted offline test hook and all 45 PipeLang
[bulk tests](../../../packages/cloud/storage/resolvers/r2/dockpipe.cloudflare.r2bulk/README.md#offline-qualification)
against that installation. The suite binds a temporary loopback TLS listener. Windows stages in a
short private temporary directory and checks the copy in the artifact
scope before reporting success.

The 0.2.4 candidate locks in `release/r2bulk-candidates/0.2.4/<target>.lock.json`
identify individual tested archives. Both consumers must use the same bytes
per target. Supply the matching cache, lock and independently reviewed lock
digest. Keep the archive with the lock. Repacking can change its digest,
even with unchanged binaries. The separate installer digest and SDK pin
remain required. The locks retain their original GitHub release identity.
The current release and its clean-checkout and provenance requirements remain
separate. The local workflow cannot promote the catalog or write to GitHub.

Assembly and clean qualification both read the native package descriptor,
workflow and test hook from the [bulk package](../../../packages/cloud/storage/resolvers/r2/dockpipe.cloudflare.r2bulk/).
After changing the uploader or native tests, rebuild and requalify all targets.
A prior signed source inventory cannot attest to the changed sources.

## Hosted inputs and offline rehearsal

Set the absolute `R2BULK_PRODUCER_BIN` and reviewed `R2BULK_PRODUCER_SHA256`
for the native candidate workflow. Its PipeLang stage generates the target
inputs JSON and source inventory from the verified tools and lock. It writes
only to a fresh hosted directory. Windows executable assets use the .exe suffix.
All candidate builds require the independently trusted producer.

For example, Linux stages `hosted/r2bulk-installer`,
`hosted/r2bulk-tests` and `hosted/linux-x64.inputs.json` alongside
`candidate/`. The inputs file records the independently checked executable
digests, SDK inventory digest, source inventory digest and target lock digest.
Keep generated inputs outside the reviewed pins until the builds and provenance
have been verified. Preserve the historical 0.2.1 and 0.2.2 locks. Comparing local
source hashes detects drift after qualification. It cannot prove how an
executable was built.

For a signed release, retain the exact manifest and archive in the
candidate cache. The expected Linux release tag is
`dockpipe.cloudflare.r2bulk-v0.2.4-linux-x64`. The hosted runner needs
`r2bulk-installer` and `r2bulk-tests` alongside the manifest and archive
at that tag. Verify provenance, signatures and public readback before
promotion. The local candidate workflow uploads nothing.

### Signed bootstrap

Set `DOCKPIPE_RELEASE_CHANNEL` before preparation and native installation.
`staging` selects `staging-public.pem` and the target tag suffixed with
`-staging`. `production` and Dockpipe's `stable` select `production-public.pem`
and the original target tag. Keep both distinct public keys under
`release/r2bulk-candidates/0.2.4/` identical across the two repositories.
For staging catalog CI, the runner fetches the Linux x64 verifier, installer,
tests, checksum inventory, signature, store manifest and package archive from
`https://packages.staging.dockpipe.com/packages/candidates/dockpipe.cloudflare.r2bulk-v0.2.4-linux-x64-staging/`.
The workflow pins the verifier independently and supplies the downloaded files
to its offline mode. The installer verifies the original signed lock and cache
without contacting GitHub Releases. Neither channel retries another key.
The installer must have its signed `SHA256SUMS` and `SHA256SUMS.sig`
beside it. For offline preparation point `R2_BULK_INPUTS_DIR` at the
signed release assets and supply the matching digest-addressed cache.
Supply the target lock and digest for direct execution. The target's
signed inputs and lock must match the checkout before the installer runs.
The installer enforces that lock's manifest and archive digests and
verifies the SDK and native tools. No credentials or key downloads are
needed for signature verification.

The local catalog job uses [prepare-catalog.yml](prepare-catalog.yml) before package
discovery. It verifies the selected lock, installer, uploader and suite
sources, SDK inventory, store publisher and suite binary. The installer
checks the actual archive and its tools. The extracted smoke hook must
pass before test paths are exported. The catalog hook then runs the 45
cases. Missing native inputs fail the job. Until the assets are published,
use an explicit offline candidate in a fresh Linux checkout.

```bash
export DOCKPIPE_RELEASE_CHANNEL=staging
export R2_BULK_INPUTS_DIR="$R2BULK_RELEASE_OUTPUT/assets"
export DOCKPIPE_INSTALL_CACHE="$output/candidate/cache"
export RUNNER_TEMP="$(mktemp -d)"
export GITHUB_ENV="$RUNNER_TEMP/inputs"
"$DOCKPIPE_BIN" --workdir "$PWD" --workflow-file "$PWD/workflows/package/package-r2bulk-release/prepare-catalog.yml" --
while IFS= read -r setting; do
  export "$setting"
done < "$GITHUB_ENV"
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only dockpipe.cloudflare.r2bulk
```

For a consumer preflight, run the same reviewed script by absolute path
from the matching consumer checkout. Replace `catalog` with `runtime` or
`store`, and use a fresh private output file. Each mode checks the
publisher source in the current checkout and installs into its declared
toolchain store. It exports offline installer settings for the subsequent
`pipelang.yml` workflow. Preparation never invokes either publisher.
No service credentials are needed. Keep `R2_PUBLISH_DRY_RUN=1` for rehearsal.
The historical 0.1.1 release remains available at its original tag.

## Signed native 0.2.4 releases

The release workflow uses embedded PipeLang control. Build the controller
explicitly in the release checkout before running it. Rebuild on each
platform whenever the workflow or SDK changes. A missing or stale controller
must stop execution before any release step.

```sh
"$DOCKPIPE_BIN" workflow build-control workflows/package/package-r2bulk-release/config.yml \
    --workdir "$PWD" --sdk "$PIPELANG_SDK_PREFIX" --sdk-sha256 "$PIPELANG_SDK_MANIFEST_SHA256"
```

The [release workflow](config.yml) consumes the exact bytes from a qualified
candidate. It never rebuilds a differently hashed archive, updates consumer
locks, promotes the catalog, selects a latest release or writes to R2.
Each host qualifies and signs only its own reviewed lock and hosted inputs.
Production uses `dockpipe.cloudflare.r2bulk-v0.2.4-<target>` and staging appends
`-staging`. Run the producer on
the target machine even when the executable was cross-compiled.

Build both entries with the [pinned build workflow](../build-publisher/README.md).
Set `PUBLISHER_PROJECT` to the absolute path of [assets/producer](assets/producer).
Select `PUBLISHER_TARGET=macos-arm64` on Apple Silicon with Xcode, LLVM
and the matching link SDK. Select `windows-x64` on Linux x64 with the
Windows native descriptor, link SDK and LLVM MinGW linker. Use the resulting
`publisher.exe` on Windows. Linux x64 remains the default.
Use a fresh absolute `PUBLISHER_OUTPUT` for each build. The workflow assembles
the installer sources and producer into a private build project.

| PUBLISHER_SOURCE | PUBLISHER_ENTRY | Output to retain |
| --- | --- | --- |
| Producer.pipe | DockPipe.Install.Producer.Run | R2BULK_PRODUCER_BIN |
| ReleaseContract.pipe | DockPipe.Install.ReleaseContract.Run | R2BULK_CONTRACT_BIN |

Use a clean checkout at the reviewed 40-character `R2BULK_SOURCE_COMMIT`.
Set `DOCKPIPE_BIN` to the exact executable extracted from dockpipe.lock.json
for the current host, version `0.6.50-staging.cli.sha4730e06bd454`.
The producer verifies its SHA-256 and version. Windows requires Git for
Windows with Git Bash and OpenSSL under `C:/Program Files/Git`, Windows
PowerShell and short absolute drive paths with forward slashes. On macOS
use physical paths such as `/private/tmp` rather than symlinked directories.
Supply the independently reviewed `R2BULK_PRODUCER_SHA256`. Use absolute
paths for all file inputs. Use Git, Bash, OpenSSL and the system archive tools. Before live publication,
Linux uses the system CA bundle. macOS and Windows require the reviewed
`release/public-ca.pem` in the clean project, as described in the installer guide.

- `R2BULK_CANDIDATE` contains the matching `candidate/cache` and `hosted` directories.
- `R2BULK_RELEASE_OUTPUT` is a new directory under a private parent outside
  the checkout. Use a new path after failure. Keep logs and source snapshots private.
- `R2BULK_PUBLIC_KEY` is the trusted PEM public key. Pin its exact file bytes
  with `R2BULK_PUBLIC_KEY_SHA256` through an independent trusted channel.
- `R2BULK_SIGNING_KEY` is a path to a separately mounted signing key outside
  source and output (e.g. P-256 PEM). Never
  commit keys or supply PEM contents as arguments. Use mode 0400 or 0600
  on Unix. On Windows the current user must own the file and be the only
  identity with an allow rule in the file ACL. Git Bash chmod is insufficient. Use disposable keys for
  rehearsals. Keep GitHub and provider credentials out of the signing job.

### Staging and production signing with 1Password

Use the existing owner-only package Environments. Each holds its own
`R2BULK_SIGNING_KEY_PEM` (unencrypted P-256 PEM with real line breaks)
alongside its channel's upload credentials. Access to the Environment
grants both capabilities. Keep the IDs in private operator configuration
as `R2BULK_STAGING_ENVIRONMENT_ID` and `R2BULK_PRODUCTION_ENVIRONMENT_ID`.
Set `R2BULK_OP_BIN` to the absolute 1Password CLI path if needed.
Never export the private PEM in the parent shell or CI.

For rotation, derive the public key on a trusted signing machine, check
its SHA-256 independently and review the two consumer pins together.
Use the selected channel's Environment ID for this command.

```bash
op run --environment "$environment" -- "$R2BULK_PRODUCER_BIN" public-key
```

Set the independently reviewed `R2BULK_PUBLIC_KEY_SHA256` for the selected
channel. Use `R2BULK_RELEASE_ACTION=staging` or `production` on each host.
Keep execution unset. Both actions qualify before accessing 1Password,
verify locally and finish with a dry run.

```bash
export R2BULK_RELEASE_ACTION=staging
"$DOCKPIPE_BIN" --workdir "$PWD" --workflow-file "$PWD/workflows/package/package-r2bulk-release/config.yml" --
```

The signer imports the PEM in memory and compares its derived public key
with the reviewed channel pin. It verifies the signature before exclusive
promotion. The private key never needs a temporary file.
If signing fails, discard that output and requalify into a fresh directory.
A directory without the verified detached signature is never a release.
For a rehearsal use a disposable key pair in an isolated test checkout.
Real publication also requires the tracked release key to match the pin.

### Disposable file-key rehearsal

Run with the execution flag unset. This invocation qualifies the candidate, signs SHA256SUMS with
OpenSSL SHA-256, verifies the detached signature and prints a dry run.

```bash
export R2BULK_RELEASE_ACTION=produce
"$DOCKPIPE_BIN" --workdir "$PWD" --workflow-file "$PWD/workflows/package/package-r2bulk-release/config.yml" --
```

The producer exports tracked source from the clean commit, checks package
identity and installed bytes, runs the hosted bootstrap offline, checks the
extracted smoke hook, requires 45 unique passes and verifies three skip and
three dry-run stages with provider operations disabled. The signed inventory
binds the archive, manifest, hosted binaries, input and lock files, relative
source inventory, provenance and qualification. Consumers retain their own
independently pinned hashes. A signature alone does not update those pins.

### Offline acceptance

Run the [native signature contract](tests/signatures.yml) once per channel.
Set `DOCKPIPE_RELEASE_CHANNEL` to `staging` or `production` and select that
channel's signed 0.2.4 assets. Supply absolute paths and independently
reviewed SHA-256 values for the signature test, producer and verifier.
The contract checks both acceptance and rejection of the opposite channel.
A direct staging installation requires `DOCKPIPE_INSTALL_MODE=offline`
and the cache prepared for staging.

Remove the signing key from the environment. Use a fresh absolute scratch
path for `R2BULK_TEST_OUTPUT`. Run the contract against the signed output
to exercise invalid catalogs, unsafe archives, ambiguous HTTP responses,
wrong tags, invalid flags, changed inventory and signature failures.

```bash
export PIPELANG_APPLICATION_STEPS=33554432
R2_BULK_INPUTS_DIR="$R2BULK_RELEASE_OUTPUT/assets" DOCKPIPE_RELEASE_CHANNEL="${DOCKPIPE_RELEASE_CHANNEL:?Select staging or production}" \
  "$DOCKPIPE_BIN" --workdir "$PWD" --workflow-file "$PWD/workflows/package/package-r2bulk-release/tests/signatures.yml" --
"$R2BULK_CONTRACT_BIN" publish "$PWD" "$R2BULK_SOURCE_COMMIT" "$R2BULK_RELEASE_OUTPUT" \
  "$DOCKPIPE_BIN" "$R2BULK_PUBLIC_KEY" "$R2BULK_PUBLIC_KEY_SHA256" false "$R2BULK_TEST_OUTPUT"
(
  cd "$R2BULK_RELEASE_OUTPUT/assets"
  openssl dgst -sha256 -verify "$R2BULK_PUBLIC_KEY" -signature SHA256SUMS.sig SHA256SUMS &&
    if command -v sha256sum >/dev/null; then sha256sum -c SHA256SUMS; else shasum -a 256 -c SHA256SUMS; fi
)
```

### Publication boundary

Set `R2BULK_RELEASE_CHANNEL` to `staging` or `production` and use
`R2BULK_RELEASE_ACTION=publish` for a separate verification pass against
the same checkout and assets. It defaults to dry run and needs no private key.
Only the literal `R2BULK_RELEASE_EXECUTE=true` authorizes remote operations,
with `R2BULK_GH_BIN` set to an absolute authenticated GitHub CLI path.
The owner must first publish the reviewed tag through the repository's
runtime-owned Git tag action. Publication follows at most four tag objects,
requires the exact commit and an HTTP 404 for release absence, creates a
verified-tag draft and uploads the closed inventory without replacement.
It rechecks source, signature and tag before making the release public with
`--latest=false`, then verifies the tag again. PipeServe reads every asset
back anonymously over bounded HTTPS and checks digests and signature before
writing `publication.json`. A draft, tag mismatch or failed public readback
requires operator review. Never resume or overwrite a partial release.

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

### TASK-055 release workflow qualification

The 0.2.1 candidate was signed at local commit
`34fd7379a941c64e2c86995f907675cf00f9f6db`. The controller and independent
verifier are subsequent consumer and release tooling. They are outside
those six signed inventories. Replacing release assets requires a new
qualification and signatures.

The signed store and runtime dry runs matched the reference object plans
for both channels on Linux x64, macOS arm64 and Windows x64. Each platform
passed 45 tests per channel. Verification rejected swapped channels,
duplicate keys and modified inputs. Local preparation covered both Linux
consumers using the offline cache. Hosted activation needs the independently
trusted verifier and the signed release assets.

The pinned DockPipe CLI built and admitted the controller on Linux x64,
macOS arm64 and Windows x64. All three verified both signed inventories in
dry runs. Windows used an isolated user-local SDK, CMake 3.31.6, Ninja
1.12.1 and LLVM-MinGW 20260616. Build the controller with the full SDK.
When nesting DockPipe jobs, clear inherited workspace bindings and run
from the clean checkout. The workflow file can live outside that checkout.

[ReleaseStep](assets/producer/src/ReleaseStep.pipe) selects the environment
and invokes the pinned producer under 1Password after qualification.
[Signer](assets/producer/src/Signer.pipe) accepts only the reviewed P-256
key. Keep private keys out of control inputs, step outputs and release
assets. The new bridge was rehearsed with a local substitute for the
1Password command and disposable keys. The real signatures predate this
tooling change.

The host checks the independent executable pin before dispatch. PipeLang
owns installation, lock and override validation, profile handling, and
publisher arguments. CI provisioning and the pre-execution trust checks
remain host operations. Use the release tools provider described in
[build-publisher](../build-publisher/README.md) for all three entries.

### Catalog CI inputs

Use the repository variable `R2BULK_VERIFIER_URL` for a public HTTPS copy
of the independently built Linux x64 verifier. Keep it outside the incoming
bulk release. The workflow pins the executable digest and DockPipe checks
it again before running [catalog preparation](prepare-catalog.yml).
Preparation checks the selected channel signature, lock, suite and source
inventory before running smoke tests. The catalog then uses the installed
native package test hook. Missing inputs must fail qualification.

### TASK-055 local 0.2.2 release

The [candidate](pipelang.yml) passed qualification on Linux x64, M6 macOS arm64 and Windows x64. The Windows binaries were cross-compiled on Linux and tested on Windows using a short isolated workspace. Both channels passed 45 tests and both publisher dry runs per paired host. The initial vault rehearsal used signed 0.2.1 tooling against localhost.

The local producer pins CLI candidate 0.6.50-staging.cli.sha4730e06bd454 from commit 4730e06bd45405ec415c719231bfb06fec9d0b34. Supply the matching archive and signed 0.2.2 assets offline. Catalog preparation uses the signed suite for smoke testing. Preserve hosted pins until release provenance and published artifacts are available.

### Current signature tests

[Signature tests](tests/signatures.yml) require an independently provisioned
`R2BULK_SIGNATURE_TEST_BIN` and `R2BULK_SIGNATURE_TEST_SHA256`, plus the
producer and verifier paths and reviewed hashes. Select staging or production
with `DOCKPIPE_RELEASE_CHANNEL` and supply the signed 0.2.4 asset directory
as `R2_BULK_INPUTS_DIR`. The tests work on copies, generate disposable keys
and need no 1Password session. Use `R2BULK_OP_BIN` for release signing
on hosts where the operator CLI is outside /usr/bin. Never run the signing
operation as part of the offline tests.
