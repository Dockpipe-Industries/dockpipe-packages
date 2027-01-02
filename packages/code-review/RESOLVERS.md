# Phase 1 semantic resolvers for local review

Design under [#134](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/134).
This describes proposed analysis inside the reviewer. A resolver derives typed
facts from dependencies. A language adapter supplies source semantics. A rule
uses facts to make a falsifiable claim. The existing local reviewer can run
without these components. No new runtime services or package installation
dependencies are required by this design.

## Dependency map

Each row lists direct prerequisites. Start at a requested rule and evaluate
only its transitive dependencies in topological order. Select optional
capabilities explicitly before planning. Reject cycles, duplicate producers
and schema mismatches. A missing producer blocks only its dependents.

| Resolver | Needs | Produces |
|---|---|---|
| Snapshot | Authorized parent and head, build inputs | Revision, source and configuration identities |
| Symbols | Snapshot, adapter bindings | Stable declarations, references, types and source ranges |
| Contracts | Symbols, independent evidence | Allowed inputs, precedence, outcome and ownership obligations |
| Control flow | Symbols, adapter control edges | Basic blocks, guards, normal, exceptional and cancellation exits |
| Dispatch | Symbols, adapter call facts | Possible targets, receiver phase and unknown callees |
| Data flow | Control flow, Dispatch, adapter effects | Definitions, uses, aliases, presence and value ranges |
| Outcomes | Data flow, Contracts | Success, failure, cancellation, ignored and translated outcomes |
| Lifetime | Data flow, Contracts, adapter cleanup events | Acquisitions, transfers, borrows, releases and outstanding duties per exit |
| Transitions | Outcomes, adapter event identities | Legal states, guards, terminal effects and correlated events |
| Concurrency | Transitions, Lifetime, adapter ordering facts | Synchronization, outstanding work and possible interleavings |
| Precedence | Data flow, Contracts | Winning layer, fallback and a distinguishing input |
| Witness | Selected rule facts, Snapshot | Affected source, path, input, expected and observed behavior, uncertainty |

Dispatch records unknown indirect targets explicitly. Perform recursive
summary refinement inside data flow with bounded fixed-point iteration.
On budget exhaustion mark affected paths incomplete. Never turn unresolved
calls into pure operations or imply that missing edges prove reachability.
A local lifetime rule need not start the concurrency resolver.

A fact carries a schema version, producer and tool versions, language profile,
snapshot and build digest, declaration ID, source span and coordinate system,
supporting fact IDs, value and completeness. Preserve original byte ranges
when translating editor coordinates. Memoize immutable outputs by these
identities, dependency digests and trust scope. A diamond computes a shared
dependency once. Cancelling one consumer releases its interest. Stop the
producer when its last consumer leaves. Invalidate descendants on changes to
a header, build flag, imported module, contract, rule or tool version.

## Adapter obligations

| Adapter | Required input and facts | Language-specific controls |
|---|---|---|
| [Go #135](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/135) | Module and workspace graph, local dependencies, toolchain, GOOS, GOARCH, tags, test variants, go/types identities, method sets and instantiated signatures | Separate absent keys from zero and typed nil from nil interfaces. Preserve tuple results, deferred argument evaluation, reverse cleanup order, channels, select and cancellation. Mark missing cgo inputs incomplete. |
| [C #136](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/136) | Translation unit, dialect, target ABI, approved compile flags, include paths, headers, macros and expansion origins | Preserve promotions, signedness, pointer aliases, indirect calls, status and out parameters, goto cleanup and explicit release. Unknown aliasing, nonlocal jumps or undefined behavior prevent exact predictions. |
| [C++ #137](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/137) | C translation-unit context plus C++ standard, overloads, specializations, base subobjects, implicit calls and exceptional edges | Select virtual targets by construction or destruction phase. Model RAII, unwinding, moves, shared ownership and locks. Require a type contract before claiming a moved-from value is invalid. |
| [PipeLang #138](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/138) | Pinned compiler and SDK, profile, checked import closure, accepted analysis schema and compiler-issued symbol, type, source and call identities | Preserve interface targets, nullable presence and declared result variants. Require compiler-exported facts for scope cleanup, lock identity, cancellation and async edges. Track missing compiler capabilities with the language owner. |

Discover support per workspace and document through #115. Freeflight can
supply verified navigation facts. A reference alone cannot establish a call,
control edge or lifetime. Reject inferred compile flags for configuration-
dependent conclusions. For PipeLang validate actual compiler receipts against
the selected schema. Never reconstruct source semantics from generated C++.
Treat build metadata as data. Do not execute build scripts, generators,
repository tests or network fetches to complete an analysis.

## Example and release checks

For a precedence rule, a contract states that an explicit false overrides
a true default. Symbols and flow distinguish an absent setting from a
present false. If a branch discards both, record the failing input and
the branch that selects the default. If zero instead means inherit, the
same branch can be correct. Without independent evidence, abstain. When
tests alone supply semantics, limit claims to their observed input domain.

For a Go to C++ comparison, bind matching operations and inputs explicitly.
Compare returned values, outcomes, observable writes and cleanup on early
exit. A deferred close and an RAII destructor can satisfy the same obligation.
An unavailable exceptional path leaves the comparison partial. Compare
identical configurations and report pre-existing defects separately.

1. Qualify the planner with fixtures for cycles, a shared dependency,
   unavailable facts, conflicting versions, stale edits and cancellation.
2. Admit each adapter independently against pinned compiler fixtures.
   Check correct, faulty, ambiguous and repaired variants plus reversal.
3. Report files offered, build admission failures, eligible functions,
   checks run, abstentions by reason, findings, human-confirmed defects,
   false positives and unresolved claims per language and configuration.
   Precision is undefined with no adjudicated predictions. Measure false
   positive rate on known correct controls and keep abstentions separate.
4. Keep development and historical qualification populations separate under
   #102. Disclose budgets, wall time and peak memory. Never promote a rule
   solely on synthetic results. Run no paid or hosted review by default.
