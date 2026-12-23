# Manifest bulk upload to R2

## Local PipeLang port

Use [config.yml](config.yml) with the pinned native bulk binary
and SDK data tool from the build-publisher workflow. Select absolute
`R2_BULK_MANIFEST` and `R2_BULK_STATE` paths, `R2_ENDPOINT_URL` and
`R2_BUCKET`. Dry run defaults to true. Configure the private `R2_PROFILE`
for an authorized transfer. The tool accepts schema-1 manifest inputs
and optional trusted receipts. It verifies immutable objects before
completion markers. The manifest path reads and writes the 0.1.1 keyed
ledger and calculates the normalized identity from absolute source mappings,
headers, completion flags, destination and trusted evidence. Use the same
absolute paths and destination when resuming. Earlier experimental list
ledgers and publisher-internal plan ledgers are distinct. Keep them separate.
An explicit null ETag and an omitted ETag both require full readback.
Their schema-1 identities differ, so preserve the original receipt fields on retry.
See [runtime publication recovery](assets/uploader/RECOVERY.md) for interrupted
catalog and pointer commits.

The SDK OpenSSL handoff must include the provider checksum operation.
Object and multipart workers run concurrently in bounded waves. The product
of worker counts must fit the maximum request budget. Successful siblings
retain their receipts if another worker fails. The coordinator rechecks
payloads before admitting a completion marker. An untagged trusted receipt
requires current readback. The default worker limits are four objects and
one part per object.

[ReceiptContract.pipe](assets/uploader/src/ReceiptContract.pipe) tests canonical
identity, keyed receipts, exclusive locking, reopening and tamper rejection.
The installed tool runs this check with `self-test` and a fresh absolute
ledger path. Run the extracted package's `tests/run.yml` through DockPipe with
independent pins for `R2_BULK_SHA256`, `PIPELANG_DATA_SHA256` and
`PIPELANG_SDK_MANIFEST_SHA256`. The hook checks the executable and helper
before use, tests status before and after a dry run, and rejects a changed
source. The source hook below also exercises the installed candidate against a loopback TLS server.

Set `R2_BULK_STAGE` to `status`, `preflight`, `transfer` or `verify` to
run one stage. The default `all` runs preflight, transfer and verify in order.
Status validates the source and identity under the same exclusive lease and
prints the keyed state without writing a checkpoint or opening a provider.
It reports a planned ledger on a cold read. Windows reports file sync and
atomic replacement. Unix reports file and directory sync.
The PipeLang executable passed isolated signed HTTPS transfer on Linux x64,
Windows 11 x64 and macOS ARM64, including parallel objects and multipart
completion. The 0.2.4 workflow dispatches the verified bulk binary directly.
Both local consumer paths now use the native installation. Keep the old
schema-1 lock for historical verification only.

## Dependency and consumer contract

Use a DockPipe build with `trusted_executable` and the verified absolute paths and digests for the
bulk binary and SDK data helper. The consumer owns the private S3 profile.
Use a fresh key for each immutable object and reserve `publish_last` for
completion markers. A successful HEAD check does not prove reconstruction.

Pass `R2_BUCKET`, an HTTPS origin in `R2_ENDPOINT_URL`, `R2_BULK_MANIFEST`, and
`R2_BULK_STATE` through the consumer's packaged workflow call. Use one stable state
path for the exact manifest and destination. Example manifest:

```json
{
  "schema": 1,
  "objects": [
    {
      "source": "objects/existing-content.bin",
      "key": "objects/immutable-content-key",
      "size": 3,
      "sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
      "publish_last": false,
      "content_type": "application/octet-stream",
      "cache_control": "public, max-age=31536000, immutable"
    }
  ]
}
```

The example SHA256 corresponds to the three bytes `abc`. Relative sources resolve
against the manifest directory; absolute sources are also accepted. Relative
parent traversal, symlink paths, unsafe keys, duplicate destination keys and
source/state collisions fail before provider operations. Sources must remain
immutable for the invocation. A source stat change during upload fails the run.
State is bound to exact canonical source mappings, destination and trusted receipts;
changing those inputs requires a different state path. Duplicate sources with
different keys are permitted; mapping and CAS deduplication belong to the consumer.

Optional `content_type` and `cache_control` fields set the object's HTTP
Content-Type and Cache-Control headers. Values must contain 1–1024 printable ASCII
characters and cannot be whitespace only. Explicit values become part of the plan
identity and are checked against current HEAD responses before reuse or completion,
including resume and trusted-receipt paths. Mismatches fail without overwrite.
When a field is omitted, the SDK default is retained and that header is not checked;
existing manifests and their state identities remain compatible. Adding or changing
an explicit header requires a new state file and cannot repair an existing immutable
object with different headers.

Bulk manifests contain immutable objects only. Consumers keep mutable catalogs,
latest pointers, release manifests and signature publication in their existing
ordered publisher, after this workflow succeeds. `publish_last` defers immutable
completion markers until payload verification; markers can run concurrently and
their order in the manifest does not define a mutable metadata transaction.

## Skip and dry run

Both flags accept only `true` or `false`. Skip defaults to false and dry run
defaults to true. Set `R2_BULK_SKIP=true` for an already-decided consumer skip: every stage
returns success with `phase: skipped` before validating destination, manifest or
SDK configuration. It performs no provider operations and writes no state. Skip
takes precedence over dry run. It does not create a verified receipt, and any
pre-existing state file remains unchanged.

Set `R2_BULK_DRY_RUN=true` to validate the manifest, local source paths and sizes,
resource bounds and state identity without opening the S3 profile.
Each workflow stage records and reports `phase: dry-run` and
`provider_operations: false`. It checks source hashes locally and makes no remote requests. It requires the same valid local inputs as
preflight. The flag is excluded from plan identity, so the same state path can be
used for a later real execution. A consumer must respect skip/dry-run mode when
checking its metadata-publication gate; only a successful real workflow produces
`phase: verified-head`. `R2_BULK_STATE` names a JSON file, not a directory.

## Resume and verification

Missing remote objects are locally SHA256 checked before upload. The uploader
calculates MD5 part digests and the expected R2 ETag. After upload, HEAD must match
size, SHA256 metadata and that ETag. Single-part and configured multipart shapes
are both checked. The ETag provides transport/content identity for this R2 path;
SHA256 metadata alone is a declaration rather than an independently computed
server SHA256. ETag is not a general S3 cryptographic SHA256 guarantee. See the
[R2 upload ETag contract](https://developers.cloudflare.com/r2/objects/upload-objects/)
and [R2 S3 API compatibility](https://developers.cloudflare.com/r2/api/s3/api/).

Existing objects are never deliberately overwritten: mismatched size, metadata,
or recorded ETag fails closed. Existing matching SHA256 metadata and size are reconciled against locally
computed SHA256 and ETag before reuse when no package journal exists. A prior package journal
with a verified local SHA256/ETag also requires the current ETag to match. HEAD
checks are repeated on resume; the journal alone cannot suppress remote checks.
The uploader requires conditional creation on single PUT and multipart completion.

For objects without SHA256 metadata, a consumer may explicitly supply
`R2_BULK_TRUSTED_RECEIPTS` referring to a JSON file:

```json
{
  "schema": 1,
  "endpoint": "https://example.r2.cloudflarestorage.com",
  "bucket": "example-bucket",
  "objects": [
    {
      "key": "objects/immutable-content-key",
      "size": 3,
      "sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
      "verification": "full-get-sha256",
      "etag": "optional exact previously verified ETag"
    }
  ]
}
```

The adapter must derive these records from completed full-download SHA256 checks;
this workflow does not create that evidence. Endpoint, bucket, key, size and SHA256
must match exactly. If an ETag was recorded it must match the current HEAD too.
Without a recorded ETag, the uploader requires a current readback. Unknown
objects without evidence require explicit reconciliation.

Each completed object is recorded using atomic replace and file fsync. POSIX hosts
also fsync the state directory and report `durability: file-and-directory-fsync`.
Windows uses an exclusive native file lock covering byte zero and reports
`durability: file-fsync-and-atomic-replace`. The tests also exercise an
existing one-byte lock file and verify that its contents survive contention
and release.
An interruption preserves completed records; a completed PUT whose response was
lost can be recovered by its current HEAD metadata. Managed multipart transfer
retries are bounded and normally abort failed uploads. Hard termination can leave
incomplete multipart uploads, so bucket lifecycle cleanup remains the operator's
responsibility. No remote deletion, bucket mutation or cleanup runs here.

## Resource bounds and status

Defaults are four object workers, one multipart worker per object, 16 MiB parts,
and at most four concurrent transfer requests. `R2_BULK_OBJECT_WORKERS` accepts
1–16, `R2_BULK_MULTIPART_WORKERS` accepts 1–8, and their product must not exceed
`R2_BULK_MAX_REQUESTS` (default 4, explicit maximum 16). `R2_BULK_PART_MIB` accepts
8–256. Inputs requiring more than 10,000 configured parts are rejected so the SDK
cannot silently change part sizes and invalidate the expected ETag calculation.
Filename-based managed uploads stream parts from disk; local hash buffers are
bounded by workers and part size. These bounds do not claim a measured RSS ceiling.

`R2_BULK_STAGE=status` prints the durable phase and per-object receipts.
`preflight`, `transfer` and `verify` can be run separately with the same environment.
The workflow runs all three in order and returns nonzero on failure.
With `R2_BULK_SKIP=true`, only the pinned uploader and a valid stage are
required. The uploader skips before resolving SDK, file or profile bindings. The final
`verified-head` summary reports object/byte totals and `full_get_performed: false`.

## Offline qualification

Build [tests/native](tests/native) with the same pinned SDK, source libraries,
link inputs and provider descriptor as the uploader. Select `Suite.pipe`
and `DockPipe.BulkTests.Suite.Run`. Keep the suite outside the release archive.
Supply its absolute path in `R2_BULK_TEST_BIN` and the independently recorded
build digest in `R2_BULK_TEST_SHA256`. Supply the three installed pins above.
Run `dockpipe package test --only dockpipe.cloudflare.r2bulk` with
`R2_BULK_INSTALLED_ROOT` set for catalog discovery. It points at the installed directory
containing `bin` and `sdk-manifest.json`. OpenSSL, a writable temporary
directory and IPv4 localhost resolution are required.

Also supply `RUNTIME_PUBLISHER_SHA256` and `STORE_PUBLISHER_SHA256` from
the verified tool lock. The suite runs 27 bulk, eight runtime and ten store
cases with a fresh certificate and synthetic profile.
The peer checks signed request headers, streamed body digests, conditional
writes and multipart order. A failed second PUT leaves a resumable first
receipt and blocks the marker. The Windows cases use real child processes.
A failed assertion or missing input fails qualification. The extracted
archive retains its separate offline smoke test.
