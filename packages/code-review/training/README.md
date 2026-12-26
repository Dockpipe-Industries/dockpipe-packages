# Context selection

This small offline experiment feeds the Codex review path. It predicts where to spend context. Its predictions cannot establish a finding.

## Reproduce a candidate

Run from the package directory on Linux. Use a fresh private output directory for each run. Both scripts take local paths only.

    umask 077
    work=$(mktemp -d)
    unshare --user --map-root-user --net python3 -ISB training/train_windows.py "$work/run"
    python3 -SB training/compile_weights.py "$work/run/weights.json" >"$work/WindowWeights.pipe"
    cmp "$work/WindowWeights.pipe" workflows/code-review.local/assets/src/WindowWeights.pipe

The first command with Python generates four variants per exercise. Each variant runs isolated Python processes for the defective and correct implementations twice, using an independent formula for the expected value and an identical deterministic input domain. A mismatch must reproduce exactly and both correct controls must pass. Failure to run an exercise is not a training label. There is no project execution, access to the evaluation ledger or provider dispatch. Training uses 10 task families, validation uses four other tasks. The two partitions share generator templates. A task's four variants are correlated.

The score sums rounded log ratios of token presence on a known defective line versus the other lines of that generated function, with add-one smoothing. Background lines are ranking alternatives. They are not a collection of real programs proved clean. The original generated Python exercises are small. Other languages, repository-level reasoning and coverage of real errors require independent evaluation. Only a reviewed weight table goes in the native build.

## Live comparison protocol

Keep each historical source pin, path and permitted metadata identical between arms. Use a fresh private journal per policy. Prepare the source-only inputs before exposing any answer key. Keep tests, repairs and adjudication separate from both arms. Reject unconfirmed turns, stale pins, unsupported claims, invalid usage and skipped files as incomplete.

Use the same Codex provider settings for both arms. Compare identical completed cases, report broader coverage separately and retain exact request hashes. Include actual reported tokens from unsuccessful attempts whenever available. If usage is missing, leave aggregate cost per finding unknown. Count a historical defect once only after independent verification of the claimed cause and trigger. A different valid issue earns separate credit. A disproved claim is a false positive. A claim with insufficient evidence stays unresolved. Evaluate clean controls separately. Report verified catches per million reported tokens alongside recall, false positives per reviewed file and the number of skipped or incomplete cases by language. A selected line, a static score or an empty preview does not establish a detection or a miss.
