# Reviewer build inputs

These are the source distributions of PipeLang.Analysis 0.1.0 and
PipeLang.Learning 0.1.0 used by the offline reviewer. Both are Apache-2.0
libraries. See the repository LICENSE and each distribution's NOTICE.
They are candidate packages from the PipeLang package work, separate from
the compiler and runtime. No sibling checkout is needed.

Keep these snapshots immutable. Update from the owning package distribution
together with the descriptor pins in the reviewer build. The compiler
checks the individual source digests. Replace the snapshots with verified
release downloads when these versions are published.
