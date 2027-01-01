# Dockpipe skills

The portable `SKILL.md` files under [skills](workflows/skills.export/assets/skills)
are the source for this package. The lifecycle tests require Python 3. The host workflow uses Bash and standard Unix
utilities. It lists IDs by default and copies each document unchanged when given
an absolute, unused destination under an existing directory.

From the packages checkout with the pinned CLI, run

```bash
preview="$(mktemp -d)"
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only dockpipe-skills
"$DOCKPIPE_BIN" package compile workflows --workdir "$PWD" --from "$PWD/packages/dockpipe-skills" --force
"$DOCKPIPE_BIN" --package dockpipe-skills --workflow skills.export
"$DOCKPIPE_BIN" --package dockpipe-skills --workflow skills.export --var "DOCKPIPE_SKILLS_OUTPUT=$preview/skills"
```

Choose a temporary output outside version control. For a standalone installed
workflow archive, use `--package skills.export --workflow skills.export`.
YAML child calls use `package: dockpipe-skills` (the configured namespace)
and `workflow: skills.export`.

Validate the exported directories with the target assistant before installation.
Move each matching directory into its skills root (for Codex, `~/.codex/skills`).
Back up corresponding legacy directories and render metadata outside discovery.
Keep unrelated skills. Refresh discovery and verify all exported IDs. Restore the
backup if needed. Older DorkPipe releases still bundle legacy IDs. Avoid rendering those
versions over a migrated installation. Current DorkPipe sources stage the
selected host skills without adding an overlay.

The workflow guide covers newer remote forwarding features. Check both CLIs
and the matching schema before using them. The catalog compiler pin only
qualifies the export workflow.

Use `dockpipe-repository-setup` for an interactive project kickoff, repository
bootstrap or backlog. It can also stop at a local plan. Supply team policies
through a separate companion skill so the shared workflow stays portable.
