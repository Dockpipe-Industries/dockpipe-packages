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

Follow a protocol row’s `review_workflow` to the matching workflow ID in the
JSON report. Its `native_check` gives the steps and failure cases to review.
The reverse list, `related_protocol`, groups operations by their primary
review workflow. A workflow can use additional operations or have only local
behavior. The checker requires each protocol ID to match its direction and
method and each review link to resolve to a known workflow.

These links identify where to investigate gaps. For example,
`ClientRequest:command/exec/write` belongs with `desktop:tools-terminal`.
Typing into Dockpipe’s workspace terminal does not exercise that App Server
method. Verify the operation separately before changing its status.

The default server notification union includes twelve methods marked experimental
in the [0.144.1 protocol declarations](https://github.com/openai/codex/blob/rust-v0.144.1/codex-rs/app-server-protocol/src/protocol/common.rs#L1626-L1699).
These cover thread settings, process events, moderation metadata and realtime
events. On upgrades, compare the server notification declarations carrying an
`experimental` attribute with the generated union. Review the intersection in
`check.py` and its version pin alongside the inventory, even if the JSON digests
are unchanged. The stable client cannot rely on receiving these events.

Two other notifications require a session created by experimental requests.
The [session controls](https://github.com/openai/codex/blob/rust-v0.144.1/codex-rs/app-server-protocol/src/protocol/common.rs#L1179-L1196)
are absent from the stable request union. Only the
[session reporter](https://github.com/openai/codex/blob/rust-v0.144.1/codex-rs/app-server/src/fuzzy_file_search.rs#L173-L224)
emits `fuzzyFileSearch/sessionUpdated` and `fuzzyFileSearch/sessionCompleted`.
Keep these version-gated until the pinned server supports stable sessions.
The file picker uses the separate one-shot `fuzzyFileSearch` response.

With `--schema-dir`, the checker requires `version-gated` status when a method
or its parameter type has a description starting with experimental or deprecated.
It reads inline and directly referenced parameter definitions. A warning on an
optional field alone does not gate the entire method. These labels are separate
from runtime capability negotiation. For example, both app list operations
carry experimental labels, and the rollback request carries a deprecation
warning. Forking through a completed turn creates a separate thread and
leaves workspace files unchanged by the fork itself.

`implemented` means the bounded source
route is present, with a source anchor; every such row still has native evidence
pending. `missing` means the complete intended interaction is absent, including
partially implemented workflows. `unavailable-upstream` means no operation for
that workflow was found in the captured stable method unions, not that the Codex
product lacks the feature. This currently applies to automation CRUD.

Each workflow with a `supported_route` links to both resolver code and a
test of that route. An anchor names one file and either a Python symbol
or a nonempty literal. The checker verifies the references. The portable
inventory tests also check that both kinds of evidence are present.
Run the linked tests separately to confirm behavior.

The supervisor negotiates initialize/initialized and validates provider-backed
model, reasoning and native-policy catalogs. Optional capability planning is
separate and does not grant authority by default. A schema-advertised method is
not a negotiated runtime capability. The [Codex descriptor](../../codex-app-server/resolvers/codex-app-server/assets/agents-provider.json)
and [Claude descriptor](../../claude-cli/resolvers/claude-cli/assets/agents-provider.json)
declare the current capability and inspection lists. The JSON report below
includes their hashes and lists so reviewers can compare them with installed
artifacts. A declaration alone cannot establish runtime support.

The largest current differences are:

- Provider threads supports browsing of indexed active and archived
  threads for the current workspace, title and message search and paged text previews.
  Local conversations support rename, archive, message search and retention
  cleanup. A selection can become a draft after review. Title search offers
  provider rename, archive and restore after confirmation. Native fork supports
  the latest verified lead thread and inclusive completed-turn selection.
  **View goal** reads a selected provider thread without resuming it.
  Check a paused goal and an empty thread. Switch selections during a
  pending read and verify that the previous objective never appears.
  On a writable turn, verify active, repeated active, paused and cleared
  goal reports produce three transcript labels and no objective or usage.
  Check that a resume-time clear alone stays silent.
  With `goal_changes`, review a paused objective and token budget, then
  check the refreshed goal. Test a stale edit and verify that no turn starts.
  Active goal creation and cross-workspace search remain open.
- Model text input and capability-gated reasoning choices are validated by the
  adapter against the provider catalog. Filter by model ID and verify that
  a hidden selection cannot be applied. Check individual model inputs and
  available reasoning choices. Open **Model provider capabilities** separately
  and verify the three reported flags without changing chat permissions.
- Context supports reviewed UTF-8 text and up to four PNG or JPEG images for
  a capable lead. Image steering targets one selected active turn or worker.
  Check automatic context compaction in a long turn. Verify that the
  assistant reply follows the status labels and that legacy notices during
  or after a compaction item never duplicate the completion. Test **Compact
  context** with a saved draft, decline first, confirm on the same thread,
  and check the next two replies after restarting. Repeat with Stop and a
  provider error. Unverified continuation must block further dispatch.
  Audio remains open.
- On the companion Dockpipe host, open **Agents** directly from main
  navigation. Start a draft, open **Show beside → Terminal** and type a
  harmless command in the existing Dockpipe terminal. Resize the pane,
  switch to Git and return. Verify the same terminal session, command
  history and draft survive. Close the pane and check focus returns to
  chat. Open Dashboards separately and verify the saved widget layout.
  Repeat on a host without side tools and verify chat still works.
- With two workers on one turn, select the one still running in Active
  agents. Finish the other and check that the count changes to 1/2
  succeeded. Interrupt the selected worker without a confirmed outcome.
  Verify Needs attention reports one success and one unknown outcome,
  without exposing either worker's prompt or answer.
- Command output is opt-in for one lead send or one manual or proposed worker, read-only and transient.
  With capture off, check that repeated Codex polls and output chunks
  produce one **Command execution · In progress** label on the correct
  run. Check that the preview stays empty.
  With Claude leading, request a Codex worker preview. Check that the
  worker is identified, the edit decision stays separate and the next
  worker starts with capture off. Verify the summary excludes preview text.
  Pause the display while the lead streams output. Check that the text
  stays fixed and **New output** appears. Resume and check the last line.
  Pause again, then switch runs, clear output or let the preview expire.
  Verify the previous text disappears in each case.
  Send to both with Codex leading and capture enabled. Pause the preview,
  focus **Stop run** and press Space. Verify the Codex turn stops while
  Claude finishes independently. Check the status changes while paused.
  Confirm terminal input never goes to the provider command. Test Codex
  command/exec independently when that route is implemented.
- In a disposable workspace, capture the final diff of a successful
  writable turn. Apply one hunk, verify untouched bytes and revert it.
  Repeat for a whole file, creation, deletion, an empty file and a rename.
  Include a zero-context insertion and deletion with both full Git blob IDs.
  Apply only the deletion and check the insertion stays absent. Revert it
  and compare the original bytes. From the final file, revert just the
  insertion and apply it again. Check the preview shows one hunk each time.
  With three independent indexed changes, apply the first, reopen the chat,
  then apply the other two. Revert in a different order. Check each
  intermediate file and confirm that ambiguous repeated insertions block saving.
  Verify that an unrelated byte change outside those lines blocks the write.
  Supply a pure rename fixture explicitly when the provider omits it.
  For a move with edits use full Git blob IDs and verify both paths after
  reversal. Cancel the review, change the source after preview, occupy
  the destination and try a truncated diff in separate runs. Verify no
  unintended writes. Record remote task retrieval separately.
- Check the file preview independently of write access.
  Select a file section with multiple hunks and check the quote excludes the
  next file. Repeat with a truncated ending and verify no file is opened.
  On a matching Git section, use **View current file** to compare the
  workspace text. Page through a file over 32 KiB with a four-byte character
  crossing a page boundary. Change the file before returning to the first
  page and verify that the snapshot clears. Reopen it. Verify that the local
  contents stay out of a draft quote, even after selecting the local text.
  Repeat with a Codex worker under a Claude lead. Verify the same file
  opens, the lead stays selected and no new turn starts. Remove Codex
  workspace file support during a read and check the pending page is
  discarded. Reopen the preview and check the button is absent.
  Select a plan step, diff hunk or arbitrary passage
  in the update viewer to quote it in a draft. Revise the latest structured
  plan to propose an ordered list of steps. The stable protocol reports
  plan updates and has no operation to replace provider progress directly.
- Native inline reviews offer working tree, base branch, commit and
  custom targets on the lead's read-only thread. Confirm a fresh route
  and a resumed route. Change the binding or complete another read-only
  lead run during confirmation and check that dispatch stops. Detached
  delivery copies an existing read-only thread into a new chat.
  The CLI command facade remains open. Reported token details include
  cached input, reasoning output and the last input's share of the reported
  model context window. Activity displays provider-reported USD estimates
  when available from Claude. Codex cost reporting remains open.
  Rate limits and account token history are separate on-demand reads for
  supported accounts. In **Usage**, check that the default quota appears
  once and additional quotas keep their own windows and limit reasons.
  Select **Refresh usage** twice while the first refresh is pending. Expect
  one lookup and no stale numbers. Check retry after failure and cancellation
  on close or a change of lead.
  Verify that names, identifiers and credit balances stay private.
  In **Provider catalog → Account token history**, compare
  the summary and newest-first daily counts with the fixture. Include a
  zero-token day and an omitted metric. Close and reopen the chat and check
  that the account results were never saved. Repeat with a signed-out
  fixture and with a provider lacking `account_tokens`.
- Open Workspace messages from the provider catalog. Verify that the
  signed-in workspace's active messages appear as plain text, archived
  notices are absent and the draft and history stay unchanged. Repeat
  with the feature disabled and with no active messages.
- Approval review distinguishes one-time commands, workspace patches and
  worker proposals. Stale requests lose their details and decision buttons.
  A writable MCP tool call supports up to eight required string enums or
  Booleans. Check that a two-value enum plus a Boolean offers all four
  combinations and both whole-request actions. Reject more than 14
  combinations without offering a partial list.
  Check that no choice is preselected. Compare the reviewed Boolean false
  with the string "false" in separate fixtures. Decline and cancel must
  each send the selected action without content.
  Other MCP forms, URLs and richer permission requests
  remain open. A writable turn
  can present up to eight non-secret questions in one reviewed submission.
  Choice fields can explicitly allow custom answers. Secret prompts remain unsupported.
- Check read-only and separately authorized writable workers. Verify only
  one writer runs per workspace. Package workers use separate provider calls.
  Provider-native subagent parity remains open.
- In Permission profiles, verify selectable and restricted IDs in a configured
  workspace. Confirm that no profiles are applied, descriptions remain hidden,
  and the list disappears when the provider drops the capability.
- In Managed requirements, compare an explicit null result with a policy
  containing only private profile names. Verify distinct messages, no names,
  no settings writes and no saved results. Repeat without the capability.
- With `skill_settings`, compare a confirmed change to an eligible local
  skill with a stale selection. Verify the refreshed state. Installation
  and managed skill changes remain outside this workflow.
- Account switching, plugin installation, MCP management, automation scheduling, remote work and
  full provider settings require dedicated capability-gated routes.

## Image steering

Use an isolated model that can hold a response open. Start a text turn and
leave a separate unsent draft. Select the active run, open **Steer…**, enter
instructions and select four distinct PNG and JPEG files. Cancel at preview.
Confirm that the original request is still the only model call. Repeat and
confirm. Release the response and check that the next model input contains
the exact prepared data URLs in order and the new instructions. Check that
the draft is unchanged and the history database contains no image data or
paths. Repeat with a text-only model and stop while a steer is pending.

With two parallel workers, open the first worker’s transcript and select
**Steer… → Clipboard image**. Review a synthetic screenshot. Run once with
PNG data and once with native Qt pixels without a PNG or JPEG flavor. Replace the
clipboard contents during review, then confirm. Verify that only the first
worker received the prepared original image and that clipboard text and
image data are absent from local history after restart.

## Native thread fork

With an isolated Codex profile and a synthetic model, complete a lead prompt
with a unique marker. Leave a different marker in the draft. Open **Fork
provider thread…** and cancel at confirmation. Verify that no request ran.
Repeat and confirm. Check that the child model input includes the parent
prompt and the new follow-up, excludes the draft and returns a different
native ID. Restart Agents. Continue both branches in their original access
mode and verify the parent never receives the child's messages. Repeat in
read-only mode. Try an archived parent and an interrupted fork and check
that neither can silently fall back to an unrelated new thread.

Complete two parent turns with different markers. Select the first using
**Fork through a completed turn**. Verify the child receives the first marker
and the new prompt without the second marker. Restart and verify the same
separation after continuing both chats. Cancel a lookup and verify that
changing the parent invalidates a reviewed choice.

For paging, use an isolated synthetic model to complete at least 65 short
turns in a single parent thread within the 1 MiB inspection limit. With
exactly 65 completed turns and no interruptions, check that the picker
starts with turns 65 through 2. Choose **Older turns** and verify that only
turn 1 remains, the previous selection clears and review requires a new
selection. The Go fixture also checks paging across an interrupted turn.

Simulate a failed terminal history commit after the provider publishes the
fork. Remove Codex from `PATH` before rediscovering providers, keeping Go and
Python available. Restart and choose **Recover provider fork…**. Assert no new model call,
a separate writer pause and exact resume. Swap the attempt, child or parent
and require rejection. Interrupt the lookup and retry without resending.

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

To produce the source report for [#56](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/56),
add `--report-json` and capture stdout in the review artifact directory.
The report separates protocol, CLI and desktop counts, includes the full
rows with inherited evidence fields, and records each reviewed schema digest.
Check `schema_checked` before relying on the comparison. Without schema
arguments it is false. A failed check exits nonzero without a JSON report.
All native evidence remains pending until reviewed separately.

To check a local package build, include
`--resolver-dir bin/.dockpipe/internal/packages/resolvers` with `--report-json`.
Use a directory with one compiled resolver archive each for Codex and Claude.
The checker compares the single regular provider descriptor in each archive
with its source bytes and records the archive name and SHA-256. A missing,
duplicate, linked or different descriptor fails the report. This comparison
does not verify other payloads or establish runtime support.

Each declaration lists required tools, read-only tool policy and any explicit
recovery requirements, default effort and ordered effort choices. An absent
effort list leaves choices to the provider and model. The report omits
`archive` when no package comparison was requested.

Both schema arguments are required together. The checker never starts a model,
reads authentication, modifies configuration or updates pins. It fails on version
changes, added/removed methods and any canonical schema structure change, including
the four method unions and all 97 standalone response schemas in 0.144.1.
These include initialization, thread resume, steering, interruption, tool answers
and approval decisions. The checker discovers files ending in `Response.json` at
the schema root and directly under numbered version directories such as `v2`.
Adding, removing or moving a response requires review even when the method
list stays unchanged. Use a fresh output directory so stale files cannot
mask a removal. JSON object key order and whitespace alone do not change
the digest. Synthetic tests exercise additions, removals, parameter drift,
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
in `inventory.json`. The checker requires one entry per workflow and includes
its steps and failure cases in the JSON report under `native_check`. A
`portable_test` names a separate local test file. Neither field records a
successful native run. For every missing protocol row, first add a method-specific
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
| tools-terminal | Opt into command output for one turn. Open Terminal beside chat, enter a command, resize and reopen the terminal. Verify shell state and the unsent draft survive. | Switch between two captured runs and check each shows only its own output. Clear one preview and verify later events for that run stay hidden. Check that terminal input goes only to the workspace shell. |
| files-diffs | After a successful writable turn, review a two-hunk file. Revert one hunk, restart, then Apply that hunk. Compare both hunks and file permissions after each action. | Change the file after review. Check that the edit stops. Cancel a writer and inspect why its patch is preview only. Repeat with a superseded patch and a text-only permission change review. |
| diff-apply, exec-review | Inspect command output and review an explicit apply action. Compare resulting files with the reviewed patch. | Approval refusal, changed files, failed command, truncated output and duplicate events |
| approvals | Check the origin, session, action and scope. Allow or deny once. Use Tab to review a worker form, press Enter in the preview and verify the request stays pending. Focus Send answers and press Space to submit once. | Duplicate, late, expired and concurrent decisions, unknown request type, changed prompt and private labels left behind after expiry |
| skills, plugins, mcp, extensions | List/configure supported extensions and observe effective runtime state | Missing capability, auth/elicitation cancellation, install failure, removed extension |
| automations | Create and inspect a separately authorized scheduler-backed task | No upstream method, unsupported provider, cancellation and permission refusal |
| remote, cloud-remote | Connect through a supported scoped remote route; reconnect to exact session | Lost connection, invalid endpoint, expired token, experimental capability absent |
| subagents | Delegate read-only work, separately authorize one writer and follow its transcript with Enter while another request arrives. Interrupt one worker. Choose Summarize worker results, inspect each attributed report and verify the reviewed prompt reaches the original lead thread only. Check provider-native delegation separately. | Deny a write, retry an expired grant and try a busy workspace. Check warnings for failed turns and for successful turns with a declined Codex change or failed Claude file tool. Change lead during review and confirm nothing is sent. |
| notifications | Enable alerts and trigger a worker question. Open it from Active agents and Needs attention. Check the exact workspace, worker and question. Confirm system notification delivery separately. | Remove notification permission. Queue an alert, then trigger a replacement question on the same worker before chat opens. Verify that it requires a new selection. |
| usage | Compare per-worker and conversation token counts and quota windows with provider evidence. | Rate limit, unknown usage versus reported zero and interrupted accounting |
| settings | Read/edit supported settings and verify managed constraints | Managed refusal, schema mismatch, invalid edit, restart persistence |

For settings on Windows, compare the provider-reported sandbox setup outcome
in chat with a separate Windows sandbox readiness check. Replay duplicate
failures with private error text. Check for one fixed label, no raw details
and no automatic setup or readiness request.

Run every supported workflow with Codex-only installation, then verify degraded
controls with Claude-only and a fake provider. Run native Linux, macOS and Windows
at the qualified package revision. Preserve redacted evidence containing OS, CLI
and desktop versions, negotiated capabilities, package/archive digests, exact
workflow, result and open gaps. Offscreen Qt tests can establish control wiring
and keyboard behavior; they cannot qualify native rendering, window integration,
installation, authentication or real-provider execution.

### Provider thread browser acceptance

Use two disposable workspaces A and B under one isolated provider profile.
Use only synthetic data and an authorized endpoint. Keep both workspaces
separate from the package sources. Install Agents and Codex App Server from
the compiled archives.

1. Create a native conversation in A with a distinctive first line. Save
   the expected user and assistant text in the test evidence. Start a fresh
   Agents conversation with Codex as its lead.
2. Open **Chat options → Provider catalog → Provider threads**. Search for
   part of the title and then for a term known to be absent. Check that the
   two queries produce the expected match and empty result.
3. Explicitly open the matching thread. Compare the preview with the
   expected text and message order. Close it. The local chat, draft, model,
   activity list and native continuation must remain unchanged.
4. From B, verify the same title is absent. A direct inspection using the
   thread ID from A must fail without returning any messages.
5. With `thread_actions` and a synthetic thread unbound to the local store,
   cancel a rename in A. Verify the name did not change. Confirm a rename,
   verify the new title, then open **Archive with descendants** from
   **Titles**. Require the `archive_descendants` capability. Check that
   confirmation stays disabled until consent covers eligible descendants
   across workspaces. Confirm only on the isolated synthetic history.
   Confirm the result moves to **Archived only** and remains readable.
   Restore it and check the title and original messages. Verify that
   stale selections and direct actions from B fail without changing A,
   and that the local chat and its draft remain unchanged.
6. When the provider advertises `thread_pages`, create more than 32
   synthetic threads and a preview with more than 64 text messages. Read
   both pages of titles and compare the combined IDs against the fixture.
   Navigate both directions in the preview and verify the exact boundary
   messages, including the original prompt. Change the search and verify
   that both panes return to the first page.
7. For `thread_search`, choose Messages. Use a phrase found only in an
   assistant reply after the first 4096 bytes. Confirm it is visible in the
   matching excerpt and in Preview matches. Page through more than eight
   threads, including a page without matches, and more than 64 matching
   messages. Verify the ordinary thread preview still shows nonmatches.
   Check the archived scope separately, and confirm workspace B cannot
   see A's matches. No search term or excerpt should appear in local history.
8. Switch to a provider without the thread browsing capability. Confirm
   the browser action disappears and no lookup starts on its own.
9. In an isolated workspace, have a fixture pause after reading a rename.
   End only the fixture chat owner abruptly and open a replacement. Verify
   that thread browsing still works while new turns and mutations are
   blocked. Let the fixture finish and check its final title. Cancel the
   recovery dialog once and check the reservation remains. Confirm the
   matching change in Workspace settings, reopen and verify that no extra
   rename or turn was dispatched. Repeat with archive and restore fixtures.

The current browser reads the provider index. It does not scan the filesystem
to repair missing records or resume a thread. A history response of 1 MiB or
more fails the normal frame limit. Use the provider to inspect such threads.

### Selected skill acceptance

1. Use an isolated Codex profile with a synthetic enabled skill. Put a
   unique marker only in the body of its SKILL.md. Select **+ →
   Send with skill** and verify that the list omits disabled skills.
2. Cancel the review and verify the draft is intact and no turn started.
   Choose the skill again, check scope and settings, and confirm. Verify
   the model fixture received both the marker and the original draft.
   Check the transcript for the chosen name and one assistant response.
3. Disable or replace the skill metadata between selection and confirmation.
   Verify the provider sends no prompt and a subsequent fresh selection
   can resume the same thread. Confirm a provider without `skill_input`
   has no skill-send action. Installation and configuration remain external.

4. With `multi_skill_input`, select two enabled skills in reverse order.
   Verify that the review shows both in catalog order and both body markers
   reach the same turn. Try five selections and check that review is disabled.
   Remove one of two selected skills and verify neither is dispatched.

### Workspace file search acceptance

Create separate temporary workspaces with distinct UTF-8 fixtures. Use
**+ → Find workspace file** to search for a non-contiguous substring.
Repeat with Ctrl+P from the composer. Type a query, press Enter, then Down
and Enter to preview. Confirm no text is attached and no turn starts.
Use Ctrl+L to replace the query and confirm the old preview disappears.
Escape should leave the draft untouched.
Confirm the result is a relative path in the current workspace. Check the
path-only action and explicit text preview separately. Change the file
after preview and verify the draft contains the reviewed text. Try a binary
file, a file over 32 KiB and a symbolic link. Confirm no text is attached.
Check that switching conversations invalidates the open search and that
a provider without `workspace_files` does not offer this command.

For a lead with `file_reference`, enter a prompt and choose **Review send
with @path** on a filename containing spaces and accented letters. Cancel
first. Confirm on the next attempt and compare the visible path, UTF-8
byte offsets and saved thread text. Check that no file contents were added.

When the lead advertises `file_references`, select two files in reverse
order. Verify that the prompt and spans use result order. Change the
selection while confirming, then retry with a removed file. Neither case
should send a turn. Confirm again with four valid files and verify that
selecting a fifth disables the send action.

### Multiple image acceptance

Use four visually distinct synthetic PNG and JPEG files with harmless metadata
in an isolated workspace. Install both packages from compiled archives. Select
the files with a text prompt. Check the order and destination in the review.
Cancel and verify that the draft is intact with no new run or provider call.
Repeat and accept. Compare the prepared image bytes and order with the four
image inputs received by the test endpoint. Confirm that no local file path
or data URL entered Agents history. Repeat with a single image on an older
provider and check that only the singular wire field is used.

### Native review verification

1. Select a review-capable lead, save a draft and open **Start code review**.
   Check each of the four scope forms. Cancel the confirmation and verify
   there is no run or model call. Confirming the working tree must mention
   untracked files. Changing chats or settings invalidates the selection.
2. With an isolated test profile, set a different default review model.
   Check that the confirmed model and effort reach the fixture. Verify
   the review appears once, without the provider's intermediate JSON or
   duplicate rollout. Verify the original draft is unchanged.
3. Confirm a second review with custom instructions. Verify exact read-only
   thread continuity. Stop during a blocked response and require an
   acknowledged interrupt and matching interrupted terminal event.
4. Confirm a lead lacking either capability has no native review action.
5. With a confirmed read-only binding and detached review support, choose
   **Review in a new chat**. Check that the original draft remains intact
   and only the child displays the findings. Restart and continue each
   read-only thread separately. Verify that a mismatched receipt leaves
   the child blocked. Check local recovery without another provider call.

## Plan and diff feedback

1. Ask an isolated Codex fixture to call `update_plan` with three steps. In
   **Chat options → Review plans and diffs**, select the second step and
   choose **Quote in draft**. Verify only that step and its status are quoted.
   Confirm no new request arrives until Send. Append a comment and compare the
   exact message received on the resumed conversation.
2. Use a diff containing two files and multiple hunks. Choose a middle hunk,
   then narrow the selection manually. Verify only the selected lines appear
   after the existing draft. Check that neither file changes.
   In a successful writable turn select a complete hunk using the passage
   list. Choose **Apply hunk…** and verify the file name and changed lines.
   Cancel first. Repeat and confirm. Check the other hunks and the other file
   are unchanged. Revert just this hunk. Repeat after an earlier hunk shifts
   the target and with an external edit between preview and confirmation.
   Verify a stale review never overwrites the external edit.
3. Repeat with an archived conversation, a changed lead, a replaced draft,
   an unavailable transcript and an oversized combined message. Verify the
   draft remains intact and the provider receives no requests.
4. Choose **Revise plan** on the most recent structured plan. Change the
   second step, reorder it and add a final step. Cancel and verify the
   original draft and plan. Repeat and choose **Add revision to draft**.
   Confirm that only the proposed steps follow the draft and no provider
   request was made. Send and compare the follow-up with the reviewed text.
   Repeat with a completed text plan containing blank lines and markup.
   Verify the editor preserves them and only the draft receives your edits.
5. While editing, deliver a newer plan. Verify insertion is refused and that
   the original proposal remains visible. Repeat with a changed draft.
