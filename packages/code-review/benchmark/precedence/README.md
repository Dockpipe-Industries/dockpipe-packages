# Go precedence experiment

This offline development harness explores the [resolver design](../../RESOLVERS.md)
under #135. The shipped reviewer does not load it. Run the code-review package
test hook with a local Go 1.22 or newer toolchain and the pinned reviewer
fixtures described in [the package guide](../../README.md).

## Analysis boundary

[The PipeLang core](shared/src/Precedence.pipe) owns the review. It receives
typed facts, selects a policy, plans inputs, checks observations and returns a
verdict. [The shared matrix](shared/src/MatrixCases.pipe) and
[contract tests](shared/src/PolicyCases.pipe) run with no Go backend.
The Go tests independently compare adapter observations and reported
witnesses with compiled Go fixtures.

The package build produces a separate Linux x64 executable named
`precedence`. The package test hook verifies `REVIEW_PRECEDENCE_BIN`
against `REVIEW_PRECEDENCE_SHA256` before running its `check` entry
point and the Go integration tests. Use the same verified absolute binary
path for direct adapter tests. Missing tools and failed transport are
errors. There is no Go policy fallback.

## Standalone targets

The policy operates on canonical Go scalar strings. It validates the kind
once, retains its zero in the policy and tests presence separately using
`IEquatable<T>`. The same source and independent matrix build for Linux x64,
Windows x64 and Windows ARM64. Only Linux x64 runs in the catalog hook.

For Windows cross-builds on Linux, set `REVIEW_TOOLCHAIN` to a writable
bundle containing the pinned Linux x64 SDK under `sdk/`. Use LLVM 22
(`LLVM_ROOT`) and the LLVM-MinGW 20260616 UCRT toolchain (`LLVM_MINGW_ROOT`).
Download the matching Windows tarballs from the [same SDK release](https://github.com/Dockpipe-Industries/pipelang/releases/tag/sdk-dev-e2f4dab806f4719befc6824474fece38a6eab48f).
Run from the catalog root with `archives` and `output` set to absolute directories.

```bash
for target in windows-x64 windows-arm64; do
    packages/code-review/tests/stage-precedence-windows.sh "$target" "$archives/pipelang-sdk-$target.tar.gz"
    packages/code-review/tests/build-precedence.sh "$output/$target.exe" "$target"
done
```

Stage each target once per bundle. Staging verifies the archive and assembles
the target runtime and system libraries. The build rejects a different link
manifest or platform provider. Keep the generated PDB with its binary.
Run the executable with `check` and `PIPELANG_APPLICATION_STEPS=4194304`
on the target before claiming execution coverage. Cross-linking alone
does not exercise the adapter or Windows filesystem behavior.

## Go adapter

ReviewSource accepts a self-contained Go file. ReviewWithTests also accepts
one same-package test file. The checker type-checks without project imports
and allows only the standard testing import in the test adapter. It never
runs supplied code. The test harness separately compiles trusted, invented
examples. Keep real repository text out of those execution helpers.

The adapter sends normalized comments, parameter identities, presence
representation, scalar literals and assertions to `plan`. It interprets
the requested guards and returns using Go semantics, then sends the same
facts and ordered observations to `judge`. Source text never becomes
an executable command. An unsupported expression produces a missing line,
which invalidates the entire witness. A non-UTF-8 Go string cannot be
represented faithfully in JSON and causes abstention.

The resolver models two optional layers and a default for bool, string or
int. Each layer uses a pointer or a value and a presence flag. The inference
path compares eight policies for layer order and per-layer zero behavior.
It accepts a bounded grammar of complete Go comments, literal assertions
and simple table loops. Tests alone limit probes to the asserted inputs.
Ambiguous, asymmetric, stale or unavailable evidence must not be reported
as a defect. A clean result covers only the checked inputs. An input error
is separate from abstention. The original explicit annotation is retained
as a fixture control.

## Applicability limit

The original development survey used 213 unannotated input combinations. It includes
repeated bodies, so it cannot estimate generalization. A separate local
survey of 72 historical Go cases and seven overlapping repository snapshots
found no inferred policies. Seventy historical files failed import admission.
Neither the 72 inputs nor the 3,589 snapshot files exposed the literal
signature required by this prototype. Real-world precision is unmeasured.

Keep this experiment out of production until package-aware admission and
representative resolver shapes are independently verified. Evaluate ordered
map lookups, variadic strings, two-argument defaults and multiple return
values against correct controls. A helper name alone never proves intent.
