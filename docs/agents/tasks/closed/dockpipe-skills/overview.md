# PKG-005 Dockpipe skills

Migrate the eight installed DorkPipe skills to one dockpipe-skills package.
Preserve local handoff behavior, rename IDs and links, audit YAML against the
runtime and schema, and verify packaged discovery before switching local skills.
Keep originals recoverable. External renderer retirement and publication are separate.

## Completed locally

[Package and export instructions](../../../../../packages/dockpipe-skills/README.md).
The pinned Linux CLI passed package tests, listed eight IDs, compiled the
workflow and ran its archive without source, including a namespace-qualified
child invocation. Codex discovered all eight exported IDs without legacy duplicates.

The workflow examples and exporter passed the Dockpipe dev schema check.
Forwarding was checked by local dry run only. No live provider, worker,
container, publication or cross-platform execution was involved.
