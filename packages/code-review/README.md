# Local Code Review

The offline Linux x64 reviewer previews a Git comparison and evaluates newly
introduced guards and the original literal division fixture. Its native
PipeLang path uses ContextRanker and PipeLang.Learning without a provider.
The opt-in Agents launcher can send selected source windows to Codex for review.

The local-learning-v2 policy trains on small generated integer domains.
It scores single-line guards with an adjacent indexed return and paired
integer comparisons of one identifier. Range checks support two comparisons
against unsigned decimal constants with spaces around the operators. For
example, `if n > 100 and n <= 9:` is unreachable for a stable integer.
The model orders the bounds and exercises values below, between and above
them. It does not infer types, operator overloads or changes between reads.
The score is a smoothed frequency
on those examples. It is not a calibrated estimate of correctness in a
project. Only scores of at least 9,000 basis points reach the report.
Inputs with different grammar, data flow or multi-line conditions can be
missed. Treat the output as leads requiring confirmation. The first eight
finding slots are available to learned checks after the literal fixture.
Existing journal entries from the previous policy cannot satisfy a new run.

## Build and test

Linux catalog CI runs `tests/ci.sh` before the Dockpipe catalog tests.
It verifies the pinned Linux x64 toolchain archive, uses LLVM 22 and
builds against PipeLang.Analysis and PipeLang.Learning 0.1.0 from
[pipelang-packages](https://github.com/Dockpipe-Industries/pipelang-packages/tree/d056d64975e1808c2d16fba0a0fc7fa9d7c7b43c/packages).
The script pins the producer commit and archive SHA-256. The build
checks the package descriptors and the compiler validates source hashes.
Only verified executable paths and digests go into the next step.

For offline reproduction, set `REVIEW_TOOLCHAIN_ARCHIVE` and
`REVIEW_LIBRARIES_ARCHIVE` to the cached ZIPs from the URLs in
[the CI setup](tests/ci.sh). Set `RUNNER_TEMP` to a scratch directory,
`LLVM_ROOT` to LLVM 22 and `GITHUB_ENV` to a fresh environment file.
Source that file with automatic export enabled before running Dockpipe
package tests. To update either dependency, verify the producer revision,
archive and package descriptors together and repeat the offline suite.

For a manual build with external library mounts, follow the steps below.

Mount the packed PipeLang.Learning 0.1.0 library at /learning read-only.
The build pins its descriptor and stages the package's ContextRanker source.
Install jq in the build environment. For a direct confirmed offline run set
PIPELANG_APPLICATION_STEPS=4194304 for the bounded large-file profile.
The existing stack launcher keeps its separately bounded allocation.

Use the SDK 0.1.0 artifact matching the manifest SHA-256 in
[the build entrypoint](workflows/code-review.local/assets/build.sh). Set
`REVIEW_TOOLCHAIN` to an absolute installed bundle directory containing
`sdk`, `link` and `platform`. Set `LLVM_ROOT` to LLVM 22 with llc and ld.lld.
Mount the verified PipeLang.Analysis 0.1.0 distribution directory
`PipeLang.Analysis` read-only at `/analysis` in the build environment. The compiler
checks its library.json digest and source inventory against the explicit
[build references](workflows/code-review.local/assets/libraries.json). The
static executable needs neither FreeFlight nor the framework files at runtime.
The SDK tools require a compatible build host with glibc 2.38 or newer.
The resulting static executables run on Linux x64 outside that build host.
The build verifies the driver and pins the SDK manifest, link SDK and native
dependencies. No sibling source checkout participates.

Run from the catalog root. Choose an absolute locked `DOCKPIPE_BIN`.

```bash
output=$(mktemp -d)
packages/code-review/tests/build.sh "$output"
(cd "$output" && sha256sum -c SHA256SUMS)
export REVIEW_BIN="$output/review" REVIEW_SUITE="$output/suite"
export REVIEW_STACK_SUITE="$output/stack-suite"
export REVIEW_PRECEDENCE_BIN="$output/precedence"
export REVIEW_PRECEDENCE_SHA256=$(awk '$2=="precedence"{print $1}' "$output/SHA256SUMS")
export REVIEW_STACK_SUITE_SHA256=$(awk '$2=="stack-suite"{print $1}' "$output/SHA256SUMS")
export REVIEW_SHA256=$(awk '$2=="review"{print $1}' "$output/SHA256SUMS")
export REVIEW_SUITE_SHA256=$(awk '$2=="suite"{print $1}' "$output/SHA256SUMS")
"$DOCKPIPE_BIN" package compile workflows --workdir "$PWD" --from "$PWD/packages/code-review" --force
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only code-review
"$DOCKPIPE_BIN" --workflow code-review.local
```

Keep the generated digests with the trusted build receipts. The test build
adds the test sources only to a temporary project. Shared review rules and scoring run in PipeLang.
Go adapter tests also compile invented Go fixtures. Bash launches tools, checks digests and
keeps the adapter input pipe open. The offline adapter tests require the
existing Agents CLI peer, Python 3 and Go for the existing resolver packages.
The default preview has no provider dependency.

## Select a layer

Use the CLI from a trusted host with a clean Git environment and authorized
repositories. The Dockpipe launcher clears inherited environment variables,
disables lazy fetch, allows no Git transports, caps virtual memory at 512 MiB
and sets a 60 second wall deadline. Direct CLI callers supply those controls.
Use an absolute physical repository root and a private, dedicated journal
directory outside the checkout.

```bash
"$REVIEW_BIN" "$repository" "$base" "$parent" "$head"
journal=$(mktemp -d)
"$REVIEW_BIN" "$repository" "$base" "$parent" "$head" "$pin" "$journal"
```

Check the printed comparison before supplying its pin. For the final working
tree, use `HEAD HEAD local` as the three revision arguments. Git supplies
tracked changes, staged renames and non-ignored untracked files. An unstaged
rename can appear as a deletion and addition. Index-only edits hidden by
later changes require a separate comparison. The user selects the immediate
parent. The application checks ancestry, pins the comparison and rejects a
stale confirmation. Git owns committed file identity. The local preview
hashes file content and retains at most 512 KiB for immediate reuse.

The fixture checks at most 128 new paths, 512 KiB per side and 8 MiB total.
Oversized inventories or Git output fail the command. Binary, skipped,
unknown and truncated entries leave coverage partial. The compiler runtime
can stop a particularly large invocation at its evaluation limit. Check the
exit status before reading results. One writer holds the journal lock.
Receipts survive interruption. Unchanged files in the same slot are reusable
when repository, parent, policy and context match. Reordering paths may cost
extra work. Unknown outcomes remain blocked pending independent reconciliation.
The journal records provisional lifecycle changes at stable line anchors.
History is bounded to 128 transitions and can contain source excerpts.
Keep journals private. No automatic human adjudication or dismissal UI exists.

## Review a local stack

List each branch tip or commit from the bottom of the stack to the top.
The base is the parent of the first layer. Each subsequent comparison uses
the preceding resolved tip. Include `local` only as the final entry, and
only when HEAD equals its parent. Omit it to review committed objects
without checking out any branch. Supply every intended intermediate tip.
Git ancestry alone cannot infer which commits represent PR boundaries.

For example, from the trusted package checkout with REVIEW_BIN and
REVIEW_SHA256 set as above, use an external private directory.

```bash
work=$(mktemp -d)
plan="$work/heads.json"
printf '%s\n' '{"version":1,"heads":["topic/base","topic/next","local"]}' >"$plan"
stack=packages/code-review/workflows/code-review.local/review-stack.sh
"$stack" "$repository" "$base" "$plan" >"$work/preview.json"
jq . "$work/preview.json"
```

Check the ordered layers, paths, and resolved commits. Then run the
deterministic offline rule against that exact preview.

```bash
pin=$(jq -er '.pin' "$work/preview.json")
journal=$(mktemp -d)
"$stack" "$repository" "$base" "$plan" "$pin" "$journal"
```

The aggregate pin binds every layer in order. The native arguments are
`repository base --stack plan` followed optionally by the pin and journal.
The offline launcher sets a 120 second deadline, 512 MiB virtual memory
limit and 1,048,576 PipeLang evaluation steps for the entire invocation.
The plan is at most 16 KiB, 16 layers and 1,024 changed entries. The
existing 8 MiB content and 128 new offline inspections are shared across
all layers. Each generated report is capped at 1 MiB.

Match the ordered reports in `stack.json` to their preview pins. Each
`layer-N.json` has independent coverage, findings, checkpoints and history.
A file edited twice is reviewed against two different parents. Repeating
the same invocation with the same private journal reuses completed entries
and spends a fresh bounded allowance on outstanding work. Always check the
exit status, pin and partial flag. A failed run can leave the prior report
on disk. Skipped, binary, oversized and unknown entries can remain partial
across repeats. There is no automatic retry or global cross-layer verdict.

## Ranked Codex review

Use this option when a whole file is expensive to send or exceeds the 6 KiB limit. A local statistical model trained on separate generated exercises ranks new lines. It uses no repository-specific labels at inference. The highest scoring eligible line anchors one contiguous after window of up to 61 lines and 3,328 bytes. The before view contains up to 1,536 bytes near the same line number. Edits can shift the corresponding old code. Cross-file plans remain available separately.

### Preview without a provider

After checking the Git preview and its pin, use the same absolute paths and a new private journal. Keep requests outside the checkout. They contain source code.

    PIPELANG_APPLICATION_STEPS=4194304 "$REVIEW_BIN" "$repository" "$base" "$parent" "$head" "$pin" "$journal" ranked-preview

Inspect the private report and the slot files ending in .request.jsonl. A planned row represents a preview with zero provider calls. A missing new anchor or fewer than two citable lines leaves the file incomplete. Reuse a journal only for the same inputs and policy. Files from a previous run can remain on disk.

### Confirm a reviewed selection

Use the included-only launcher below with the final argument confirmed-included-ranked for one Codex file or confirmed-included-batch-ranked for a batch. Use a different journal from the preview. Changing the journal changes the local state directory. The ranked mode does not accept an additional sample plan. All existing consent, resolver identity, quota and no-tools checks apply. It is opt-in. Neither the training script nor preview invokes an LLM.

For a frozen single-file Codex run, optionally set `REVIEW_EXPECTED_REQUEST_SHA256` to the lowercase SHA-256 of the exact newline-terminated request. Use an empty private journal and the same logical journal path used for the preview. The state directory is part of the request. Bind a different physical directory at that path for each arm. The launcher rejects this option for batch or Claude runs. A mismatched request stops before adapter dispatch. The transport saves only the digest in `request.sha256` and removes the transient request. The digest alone establishes neither dispatch nor completion. Verify it alongside the resolver and binary identity, source pin, first-run report and provider usage. Existing confirmation and included-only billing requirements still apply.

The LLM receives source evidence without the ranker's score. It must explain a concrete failure and cite two distinct visible lines by their absolute IDs. The validator checks the scope, path, provider, line references, exact focus and inherited text against the pinned source. This establishes citation integrity. A separate reproducible check is needed before a claim can count as verified. Partial views retain sampled status across retries even when the model returns an empty list. A cached sample cannot close a finding outside its scope.

See [training and measurement](training/README.md). Prompt bytes, schema bytes and source coverage are diagnostics. Only a completed provider response supplies actual token usage.

## Included read-only reviews


The Linux launcher accepts a trusted external resolver assets directory, an
independently verified digest, one confirmed preview pin and one provider.
Only use this on data approved for that provider. The default prompt contains the
path and complete before and after text of **one** changed file. Ranked mode
sends the selected portions instead. Check both
versions for private data first. Explicit samples also include the approved
excerpts and optional dependency text described below. Use a clean trusted PATH with Go 1.22+
before any older Go, Python 3, jq and the selected provider CLI. Run from a
trusted directory outside the reviewed checkout.

The launcher requires an explicit included-only decision for each invocation.
Sign-in and remaining quota alone cannot establish that overage billing is
disabled. Do not use it with pay-as-you-go or unverified access. It checks
for ChatGPT login or a first-party Claude Pro or Max subscription, strips
inherited API-key variables and never falls back to another provider. The
provider still owns sign-in, account settings, session persistence and billing.
Use only a reviewed Codex resolver build with the prompt-only restriction.
The resolver disables shell tools and verifies effective configuration.
If user-level MCP servers remain enabled, set DOCKPIPE_AGENTS_DISABLE_MCP
to their comma-separated names to disable them for this child only. Claude
uses its existing safe-mode, no-tools, strict-MCP read-only path.

Supply RESOLVER_SHA256 from a trusted installation receipt. The inventory
digest is SHA-256 over the output of the following command in the verified
assets directory. Reject symlinks and special files.

```bash
find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum
```

Choose a private 0700 directory outside the checkout and reuse it only for
the same provider and review. Preserve it across retries. Launch explicitly
after checking the preview, content, provider and billing policy.

```bash
packages/code-review/workflows/code-review.local/review-included.sh \
    "$repository" "$base" "$parent" "$head" "$pin" "$journal" \
    "$provider" "$resolver_assets" confirmed-included
```

The preceding command permits exactly one changed file. For multiple files
in a single comparison, explicitly select `confirmed-included-batch` instead.
For a stack, use the aggregate preview pin and a **separate** private
provider journal. Only authorize a batch when all selected inputs and
up to eight turns are approved for that provider.

```bash
packages/code-review/workflows/code-review.local/review-included.sh \
    "$repository" "$base" --stack "$plan" "$pin" "$provider_journal" \
    "$provider" "$resolver_assets" confirmed-included-batch
```

Batches run sequentially with a fresh prompt per eligible file. There is
no shared model conversation or inference across files. A batch has
1,048,576 evaluation steps and starts at most eight turns. It reserves
room for the next 16,384-token response and usage total within a shared
65,536 reported-token allowance. If insufficient allowance remains, the
remaining entries are marked truncated. Every continuation requires
explicit authorization. Never treat the usage limit as a billing guarantee.

The launcher uses a user systemd scope with a 1 GiB memory limit, 128 tasks
and a 150 second outer timeout. The dispatcher limits the provider to 120
seconds per turn, 6 KiB of target source per file, 64 KiB of event data,
32 KiB of answer text and eight findings. Each contiguous run of text
deltas counts as one of 128 logical events. The application validates each
frame independently and caps the stream at 512 physical frames. A control
event ends the run. Malformed JSON, interrupted streams, tools and missing
terminal confirmation still fail closed. It rejects missing usage and totals over 16,384 tokens **after**
dispatch. Neither adapter can enforce that as a generation cap. Cost is
unknown. Failure or cancellation can leave private request or provider state.
An unknown checkpoint prevents automatic resubmission for the same identity.
Reconcile it independently before changing the journal or resolver identity.
The default preview and offline suite never start a live provider.

The Codex resolver reports a skills refresh and a configuration warning as
separate notices. A skills refresh leaves the answer, usage and warning flag
unchanged. A configuration warning sets `configuration_warning` for the report.
If Codex reports exhausted attempts followed by terminal failure, the reviewer
returns `review.provider_attempts_exhausted`. A conflicting success cannot
supply a review. Unknown tool events remain blocked. No notice authorizes a retry.
An older warning flag alone cannot distinguish a refresh from a real warning.
Offline reclassification requires the original event stream and pinned inputs.

A second opinion needs its own inclusion check, explicit invocation and
separate journal. To compare both successful reports locally, use the same
snapshot pin and pass the Codex report first. This step sends nothing.

```bash
"$REVIEW_BIN" compare-opinions "$pin" "$codex_report" "$claude_report"
```

For stacks use `compare-stacks` instead of `compare-opinions` and provide
the two stack.json files. Use the same stack evaluation budget for large
reports. Matching is by ordered layer, file and identity, so overlapping
edits from different layers remain separate.

Exact agreement combines attribution. Differences in severity, confidence
or fix remain visible. The comparison expects private trusted reports and
checks the snapshot and provider bindings. Token counts describe the current
invocation only. Reuse contributes zero new tokens.

## Shared evidence and resolver ownership

| Capability | Boundary |
| --- | --- |
| Git and git-review | Git supplies local comparisons. Hosted reads, authentication, discussions and pagination stay in git-review. |
| Dockpipe | Owns workspace authorization, workflow execution and installed resolver discovery. The Git view is outside this package. |
| Agents #47, #49, #50, #54 | The v1 session reader rejects interactive requests and unconfirmed responses. Smoke tests use both existing source resolvers with their offline peer. Selection, budget and failure paths are checked without billing. Live calls require explicit included-only authorization and an isolated prompt-only resolver. |
| Story, CI, runner and model | Independent capability selection is tested with fixtures. No runner dispatch or story writes. |
| PipeLang.Analysis | Independently versioned package shared with FreeFlight. It owns location validation, bounded selection, deduplication and snapshot checks. |
| Code Review | Supplies the selected paths, pin and limits, retains provenance and reports gaps. A host may provide evidence from any authorized provider. |

An optional seventh argument after the journal names a bounded JSON evidence
file. The caller must bind the selected source and snapshot to the authorized
analysis query. See [Intelligence.pipe](workflows/code-review.local/assets/src/Intelligence.pipe).
Supply version 1, root, pin, source and the unmodified definition and references
reply objects. Locations use the original zero-based coordinates. Stale,
unavailable or truncated context is explicit. The application cannot attest
the caller's index revision independently. References do not establish call
or test edges. The report stays partial, and the full snapshot and evidence
digest invalidate stale work. Live language-server orchestration remains
outside the review package.

## Replay and scoring

Keep historical manifests, scoring keys, raw requests and receipts outside
the package. Review each comparison against its immediate parent and keep
disputed labels separate. Use synthetic inputs for the offline test hook.

[Score.pipe](tests/Score.pipe) takes independently versioned human labels and
explicit thresholds in basis points. Precision uses distinct eligible reports,
recall uses known confirmed defects, duplicate rate counts extra occurrences,
stale rate uses verified fixes and coverage counts reviewed file entries.
Disputed IDs stay separate. The known-answer thresholds are synthetic. Adoption
requires agreed thresholds, a comparable baseline and human adjudication.

## Review history and cross-file samples

Only the review adapter
opts Codex into ephemeral threads. Automated story work remains visible and
resumable. The local journal still records provider outcomes.

For an explicit sample, append the absolute context file path and its
independently approved SHA-256 to the included launcher arguments. Inspect
both the selected sources and supporting material before authorizing release
to the provider. Use a private file outside the checkout. The UTF-8 format
has a header of `review-context-v1 SPACE preview-pin` (one literal space),
then one to eight LF-separated rows without a trailing LF. Each row contains
a compact version 1 PipeLang.Analysis Evidence JSON object for one source
using its layer pin. Optional tab-separated fields after that object are
lines of advisory dependency text, up to 128 lines and 3072 bytes including newlines.
These lines are unverified and cannot serve as corroborating citations.

Selection uses one to three distinct zero-column locations in other regular
files at the committed head. Each excerpt spans up to eight lines on each
side, with 64 KiB per blob and 5120 bytes combined per target including
dependency text. All rows must resolve before dispatch. Local snapshots
are unsupported for this mode. The approved plan digest participates in
checkpoint identity. The sample never implies full stack coverage.

### Scoped citations

Context reviews use response policy v3. The input plan versions and the
stored finding format stay unchanged. Use the matching reviewer and scorer
builds. Earlier response checkpoints cannot be reused. Reconcile any
outstanding turn before starting a new batch.

The reviewer labels each target line with its one-based number, such as
`T42`. A supporting excerpt uses its one-based position in the selected
list and its original file line. For example, `E2.87` identifies line 87
in the second excerpt. The ID ends at the first vertical bar. The same
text can appear at multiple locations without ambiguity.

The response must echo the supplied `scope`, even for an empty findings
array. This 24-character hexadecimal prefix of a SHA-256 digest binds the
ID namespace to the layer pin, approved plan digest and target path. The
full pin and plan digest remain part of review and replay validation.
Each finding must supply a target ID as `evidence` and a different target
or excerpt ID as `support`. Omit the numeric `line` field. Plain reviews
without a context plan retain their existing line and evidence fields.

PipeLang resolves both IDs against the exact source windows. It derives
the target line, evidence text and supporting location for the report.
IDs are case-sensitive. Quotes in place of IDs, advisory text, unknown IDs, stale scopes,
zero-padded numbers and excerpt IDs used as targets fail validation.
Both resolved lines need at least four bytes after trimming ASCII spaces,
tabs and carriage returns. Equal trimmed lines and inherited target lines
are rejected. One bad finding invalidates the entire response without an
automatic retry. A valid reference identifies source text. Executable
probes and independent review still assess the claim.

### Schema-constrained Codex responses

For an approved context sample, PipeLang builds a closed JSON Schema from
the scoped IDs before sending the prompt. Codex must return the exact scope
and select individual evidence and support IDs from the eligible target and
excerpt lines. The schema also restricts confidence, provider, severity and
the number of findings. It contains no source lines, test results or scoring
labels. A missing target, fewer than two eligible lines or more than 450
eligible lines stops dispatch. The existing request size limit still applies.

Codex must also supply `focus`, an exact expression from the cited target
line. Use 4 to 128 UTF-8 bytes with no surrounding spaces or tabs. The
expression must occur exactly once on that line, including overlapping
matches. PipeLang checks this independently on receipt and benchmark
replay. It never moves a claim to a nearby line. The report keeps the
complete trimmed line as evidence and the raw response retains the span.

The resolver sends the schema on the ephemeral read-only turn. A failed
structured turn is never retried as plain text. The schema-v2 checkpoint
policy separates these turns from earlier context reports. Ordinary
diff-only requests and Claude requests keep their previous protocols.

The validator independently decodes the raw answer and checks the actual
path, scope, provider, citations and inherited lines. A schema can constrain
the shape of a claim but cannot establish that the cited lines prove it.
Keep the matching scorer with each benchmark run.

### Prioritizing callers and contracts

Use `review-context-v2` with the same preview pin and newline rules as v1.
Each row is one compact Evidence object, a tab, then a comma-separated list
of roles. Use one role per distinct location in PipeLang.Analysis order
(definitions then references, retaining first occurrences). A plan author
must verify each role against the pinned code. The dispatcher verifies the
file and location but cannot infer a call graph from a list of coordinates.

* Mark the invoking workflow or call site as `caller`.
* Use `contract` for a compatibility test, legacy implementation or documented
  interface that the target must preserve.
* Use `example` for an existing usage example exercising the same interface.
* Use `reference` for other secondary context.

The selector reserves the first slots for all callers and contracts, keeping
their relative order. It fills remaining slots with examples first and
then references, preserving Analysis order within each group.
For example, `reference,reference,caller,contract` selects locations 3, 4
and 1. Supply one to three primary locations per target. A mismatch, unknown
role, missing primary evidence or more than three primary locations blocks
dispatch. Up to eight unique candidates are considered. Only selected Git
excerpts can corroborate a finding. This format excludes advisory text.
The combined 5120-byte limit still applies.

For a Codex context run, append `medium` or `high` after the context digest
to request that effort explicitly. Without the extra argument the resolver
retains its default. The effort is part of the checkpoint policy. Never
change it to retry an unknown outcome. Use a separate approved journal
for each arm of a matched comparison.

## Semantic analysis roadmap

See [the Phase 1 resolver map](RESOLVERS.md) for dependencies, language contracts and qualification gates.

The [Go precedence experiment](benchmark/precedence/README.md) is exercised by the offline test hook with Go 1.22 or newer. It does not affect review results.
