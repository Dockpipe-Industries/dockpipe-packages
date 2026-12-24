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
