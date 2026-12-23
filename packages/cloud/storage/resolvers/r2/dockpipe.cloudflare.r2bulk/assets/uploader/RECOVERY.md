# Recovering a runtime publication

Keep the plan, its source files and the publication output directory together.
Use a single writer for a destination. The local lease covers one output
directory and cannot coordinate separate directories or hosts.

A fresh publication refuses an existing immutable catalog. After verifying
payloads and writing earlier metadata, the uploader checkpoints
`publishing-catalog` before the create-only catalog request. If that request
or the pointer update fails, rerun the same plan with its original ledger.
Transfer and verification recheck the payloads without erasing this checkpoint.

Commit rechecks the metadata sources and reads back the earlier objects and any
existing catalog with generation preconditions. Their bytes and requested
headers must match. A missing catalog can only be created. The pointer must
still advance, using the generation read on this attempt.

If the pointer update succeeded but its acknowledgement was lost, a retry
refuses the equal version. Inspect the published pointer, catalog and plan
before declaring success. Stop on differing bytes, a newer pointer or a lost
ledger. Do not delete the immutable catalog or edit the ledger to force a retry.
