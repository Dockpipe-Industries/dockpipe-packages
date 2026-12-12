# Agents parity inventory

This is the review inventory for [#48](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/48),
with unmet interactions owned by [#52](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/52).
It is not a Codex parity signoff. The current scope has basic source routes and
portable fixtures; native desktop and real-provider acceptance remain pending.
A disabled control, parsed notification or method in a schema does not establish
working interaction parity.

`inventory.json` pins installed `codex-cli 0.144.1`, observed 2026-12-12. The CLI
reference comes from `codex --version` and `codex --help`. The protocol reference
comes from its previously generated default App Server JSON schemas. The inventory
contains operation names and canonical SHA-256 digests only, without vendored
schema definitions. Each of 166 protocol rows records direction/schema file,
operation, classification, version, owner, UI route, source, test, limitation and
follow-up. Common fields are inherited from `defaults.protocol` or
`defaults.workflows`; `check.load_inventory()` materializes each complete row.
Thirty-six separate desktop/CLI workflow rows cover the broader product
interactions. Desktop reference version and native captures have not been obtained;
those rows are an explicit acceptance checklist, not a complete verified inventory
of a particular Codex Desktop release. Add evidence-driven rows during that pass.

The schema includes methods whose descriptions say experimental or deprecated,
even in default generation. Such rows are `version-gated`; their presence does not
permit experimental capability enablement. `implemented` means the bounded source
route is present, with a source anchor; every such row still has native evidence
pending. `missing` means the complete intended interaction is absent, including
partially implemented workflows. `unavailable-upstream` means no operation for
that workflow was found in the captured stable method unions, not that the Codex
product lacks the feature. This currently applies to automation CRUD.

The supervisor negotiates initialize/initialized and validates provider-backed
model, reasoning and native-policy catalogs. Optional capability planning is
separate and does not grant authority by default. A schema-advertised method is
not a negotiated runtime capability. The bridge descriptor currently advertises
resume, cancel, model, reasoning, read_only, steer, approval and question. The inventory deliberately
does not equate those eight declarations with the entire App Server or Codex UI.

The largest current differences are:

- Chat navigation, archive, rename and search operate on local conversation
  metadata. Current-transcript find, reviewed selection-to-draft fork and archived
  chat retention cleanup are also local features; they do not implement native
  provider fork, thread listing, archive or global search.
- Model text input and capability-gated reasoning choices are validated by the
  adapter against the provider catalog. The picker lists models and their effort options on demand.
- Context and file attachment copy reviewed UTF-8 text; images and audio are absent.
- Tool labels, bounded plan/diff text previews and token summaries omit terminal
  output, interactive diff/plan actions, review flows, cache accounting, costs
  and detailed usage. Rate limits are available for supported accounts.
- Approval decisions have a source route, but complete action/scope rendering,
  richer permission requests, multi-question forms and MCP elicitation need work.
- Package-owned readonly workers are separate provider calls; they do not establish
  provider-native subagent parity.
- Account switching, skills configuration, plugin installation, MCP management, automation scheduling, remote work and
  full provider settings require dedicated capability-gated routes.

## Repeatable offline checks

Run the portable source/reference tests through the owning package test workflow
with an explicitly pinned Dockpipe binary. The standard Agents test discovery
includes `tests/test_parity.py`; it does not require Codex or a schema directory.

```bash
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only agents
python3 -B -m unittest discover -s packages/agents/tests -p test_parity.py
python3 -B packages/agents/parity/check.py
```

The last command validates inventory coverage and source anchors only. It explicitly
reports that schema drift was not checked. For the independently generated schema:

```bash
python3 -B packages/agents/parity/check.py \
  --schema-dir /tmp/reviewed-codex-schema \
  --codex-version 0.144.1
```

Both schema arguments are required together. The checker never starts a model,
reads authentication, modifies configuration or updates pins. It fails on version
changes, added/removed methods and any canonical schema structure change, including
method definitions and separately pinned model-list and thread-start responses. JSON object key/whitespace changes alone do not
change the digest. Synthetic tests exercise additions, removals, parameter drift,
version changes, malformed unions and missing source anchors.

For an upgrade, generate schemas using the exact reviewed installed executable
into a temporary artifact directory, without experimental flags:

```bash
/absolute/path/to/codex --version
/absolute/path/to/codex app-server generate-json-schema --out /tmp/reviewed-codex-schema
```

Run the checker against that explicit version. Review each difference and update
the authored inventory only after its method classifications, mappings and tests
are reviewed. Never silently refresh digests as part of the check. Schema drift
can reveal an API change, but a matching schema cannot establish desktop UI parity.

## Native acceptance matrix

Each workflow identifier below matches the `README.md native matrix` test field
in `inventory.json`. For every missing protocol row, first add a method-specific
fake App Server fixture with capability-present/absent cases, then demonstrate its
mapped native workflow. The existing drift command checks operation coverage;
it does not substitute for an interaction that has not been implemented.

| Workflow IDs | Reproducible native acceptance | Required degradation/failure cases |
| --- | --- | --- |
| chat, resume | Launch installed Agents with only Codex; send, stream, reopen and follow up after restart | Missing provider, revoked auth, interrupted/unknown turn, stale continuation |
| accounts, auth-doctor | Sign in/out and switch the selected account through a supported scoped route | Expired auth, refresh refusal, no credentials in evidence |
| models-reasoning, reasoning-choice, policy | Enumerate provider choices, choose model/effort, verify effective policy | Model unavailable, changed capability catalog, unsupported policy denied |
| projects, threads, search, archive, local-fork, local-retention, transcript-search | Open two workspaces; list/read/fork, search, archive/unarchive provider threads | Cross-workspace isolation, stale IDs, local versus provider state clearly identified |
| multimodal, context | Preview and submit text, image and supported context; verify exact provider inputs | Unsupported MIME, size bound, cancelled preview, attachment revoked |
| plans, review, plan-preview, diff-preview | Start plan/review, stream updates, inspect final state and follow up | Capability absent, invalid review scope, cancellation midstream |
| tools-terminal, files-diffs, diff-apply, exec-review | Inspect tool output and diff; review an explicit apply action; verify resulting files | Approval refusal, changed files, failed command, truncated output, duplicate events |
| approvals | Present origin/session/action/scope; allow or deny exactly once | Duplicate, late, expired and concurrent decisions; unknown request type |
| skills, plugins, mcp, extensions | List/configure supported extensions and observe effective runtime state | Missing capability, auth/elicitation cancellation, install failure, removed extension |
| automations | Create and inspect a separately authorized scheduler-backed task | No upstream method, unsupported provider, cancellation and permission refusal |
| remote, cloud-remote | Connect through a supported scoped remote route; reconnect to exact session | Lost connection, invalid endpoint, expired token, experimental capability absent |
| subagents | Delegate, identify exact worker/native agent, interrupt and inspect result | Worker failure, provider capability absent, concurrent requests, no implicit context sharing |
| notifications, usage | Trigger attention and system notifications; compare token/quota values to provider evidence | Rate limit, no notification permission, unknown usage, interrupted accounting |
| settings | Read/edit supported settings and verify managed constraints | Managed refusal, schema mismatch, invalid edit, restart persistence |

Run every supported workflow with Codex-only installation, then verify degraded
controls with Claude-only and a fake provider. Run native Linux, macOS and Windows
at the qualified package revision. Preserve redacted evidence containing OS, CLI
and desktop versions, negotiated capabilities, package/archive digests, exact
workflow, result and open gaps. Offscreen Qt tests can establish control wiring
and keyboard behavior; they cannot qualify native rendering, window integration,
installation, authentication or real-provider execution.
