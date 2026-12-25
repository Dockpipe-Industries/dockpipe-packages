---
name: dockpipe-package-authoring
description: Use for first-party Dockpipe package authoring, package.yml metadata, resolver assets, package-owned workflows, package tests, and pinned binary selection.
metadata:
  short-description: Author Dockpipe packages
---

# Dockpipe Package Authoring

Use this skill for package tree changes.

## Package Boundary

Packages ship YAML, assets, resolver/runtime wiring, prompts, skills, policies, examples, and tests.
They do not inject product-specific behavior into Dockpipe core.

## Hard Rules

- Keep package logic inside the package tree.
- Select an absolute `DOCKPIPE_BIN` matching the repository lock. Verify the version.
- Use shared SDK helpers where possible.
- Do not copy local caches, env files, generated state, or binaries unless the package explicitly owns them.
- Keep package tests self-contained.

## Checks

Set `PACKAGE_NAME` from the manifest and use absolute paths for `PACKAGE_REPOSITORY` and `PACKAGE_SOURCE`.

- `"$DOCKPIPE_BIN" package test --workdir "$PACKAGE_REPOSITORY" --only "$PACKAGE_NAME"`
- `"$DOCKPIPE_BIN" package compile workflows --workdir "$PACKAGE_REPOSITORY" --from "$PACKAGE_SOURCE" --force`
- `"$DOCKPIPE_BIN" package compile resolvers --workdir "$PACKAGE_REPOSITORY" --from "$PACKAGE_SOURCE" --force`
