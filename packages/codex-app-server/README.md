# Codex App Server

Install the `codex-app-server` resolver to make the `codex` provider available to
Dockpipe Agents. The resolver advertises the `agents.chat` capability, and Agents
loads `assets/agents-provider.json` from the installed resolver. It requires a
signed-in Codex CLI, Python 3.9 or newer, and Go 1.22 or newer on `PATH`. The
launcher builds the standard-library-only bridge in the user's cache and runs it
in the requested workspace. The launcher resolves executable links before
use. Supported Codex targets are the direct executable and the npm package's
`@openai/codex/bin/codex.js` entry point. Keep both tools and the build cache
outside the workspace. The build uses the installed Go toolchain, ignores
workspace modules and disables module downloads, including direct lookups
for private modules. The bridge requires no external Go dependencies.

The adapter starts one direct Codex App Server stdio session for a turn. It
streams text, validated tool activity, bounded plan and diff previews, token
usage, and exact one-time approval requests. Agents can steer an active turn or cancel it. Closing input requests
cancellation. A cancellation is confirmed by the matching terminal event.
Each turn diff replaces the previous preview. For an empty diff, a body
over 8 KiB or text rejected by the preview filter, the adapter sends only
the `Diff update` heading and its newline. This retires any earlier patch
without forwarding the rejected text.

After a committed start, Stop allows up to three seconds for the exact native
turn ID and setup to finish within the host's five-second shutdown window.
An interrupt can follow a written steer before its reply arrives. All Stop
paths share a four-second deadline for terminal confirmation, including
time spent waiting for setup. The last second is reserved for shutdown.
If the turn ID or interruption cannot be confirmed, the outcome remains
unknown.

The optional `file_reference` start field identifies the exact relative path
in a visible final `@path` paragraph. The resolver checks the workspace
path using file metadata and sends one `text_elements` span in UTF-8 byte
offsets. It leaves the prompt intact, does not read the file or expand a
path, and grants no additional access. Ordinary prompts stay plain text.

The optional `file_references` capability permits a list of two to four
distinct paths instead of `file_reference`. The prompt ends with a blank
line and one @path per line in list order. Each marker gets its own UTF-8
span. If any path is unavailable, the resolver refuses the whole turn.

An Agents start request can name a model advertised by Codex, or use the
provider's advertised default. A request can select any reasoning effort
advertised for the model, including `none` and `minimal` where available. With no
explicit effort, the adapter requires the pinned `high` default to be
advertised for the selected model. A native thread can be resumed for a new prompt
when this adapter has verified its idle state in the same workspace and policy.
With `ToolProgress`, the active thread and turn can report changes to
the buffering indicator and one nonempty model verification notice.
Model names, suggested alternatives, verification values and reasons
are omitted. These notifications never select a model or grant access.
A `model/rerouted` event or reroute flag still disconnects the resolver.
The bridge reports an unknown outcome for an attempted turn even if
the notification arrives before the turn acknowledgement.

The ordinary frame limit is 1 MiB. A stable thread resume response can
carry up to 16 MiB including prior turns. The resolver discards that history
before validating the remaining metadata against the ordinary limit. Larger
frames fail closed. No experimental resume flags are used.

A turn takes a per-thread operating-system lock before startup. The original
claim remains available through preflight and preparation. If preparation is
interrupted, the next invocation can reopen the prepared claim under the same
lock and must still verify the native idle thread. The bridge consumes the
claim at the prompt write boundary. If the transport confirms that no write
started, the bridge restores the prior claim after any pending commit finishes.
If cleanup exceeds the shutdown deadline, it reports lost continuation.
A timeout during the write leaves delivery uncertain and closes the session.
During an active turn, a validated `account/updated` or
`account/login/completed` notification keeps the disconnect behavior
and reports a fixed reminder to check the account. These process-wide
notices cannot confirm ownership of the session. The bridge drops the
login ID, sign-in result, error text, authentication mode and plan. It
does not refresh account information, sign in or retry the prompt.

During an active turn, a matching `thread/closed` or `thread/deleted`
notification disconnects the session with a distinct unknown-outcome
message. The bridge does not infer completion, retry or publish a resumable
successor from either notice. Malformed and unrelated notices still fail
without attributing a closure or deletion to the user's thread.

After dispatch, a successor claim requires a terminal event, a correlated idle
notification, and a confirmed clean child shutdown. The bridge syncs a
recoverable successor before retiring its consumed predecessor. If retirement
fails after the successor sync, the terminal event retains the confirmed review
thread and reports pending cleanup. The next reservation retries retirement
under the thread lock before dispatch. If publication
is interrupted after the successor is staged, the next invocation can complete
it under the same lock and must still verify native idle state. An interruption
before the verified successor is staged leaves a possibly dispatched claim
unavailable. A loss of continuation is reported alongside the confirmed turn
outcome. Recovery requires an idle snapshot with a confirmed completion audit.
Earlier development snapshots without this marker cannot resume. The bridge
can read existing claim records. Older bridge builds cannot read the extended
claims created by recoverable publication.
Agents supplies a private
`state_dir` outside the workspace. Standalone use defaults to the user's
Dockpipe configuration directory.

The bridge syncs claim files and their containing directories where supported.
Windows continuation uses file sync and same-directory renames for
process-level recovery. Directory metadata syncing and power-loss durability
remain unqualified on Windows. The bridge exits with a nonzero code when it cannot
confirm that its native child stopped, even if it reports a confirmed turn result.

The Agents bridge enables the supervisor's optional `ToolProgress` projection.
For commands, file changes and MCP calls, the ordinary `tool` frames carry
fixed request and outcome labels. A correlated MCP progress message produces
at most one marker per item. No server-supplied progress text, command output,
arguments or results enter these labels. Missing completion never implies
success. Other supervisor consumers keep the original start-only labels by default.

For a matching file item, each `item/fileChange/patchUpdated` replaces
the pending patch preview. An empty or unreviewable revision invalidates
the previous scope. With `ToolProgress`, only the first revision produces
a fixed progress label. Legacy `item/fileChange/outputDelta` text never
enters the transcript or command output.

With `ToolProgress`, `hook/started` and `hook/completed` produce fixed event
and status labels only for a matching active turn. Early notices wait for
turn acknowledgement. Thread-only notices and late asynchronous completions
do not produce labels. A hook outcome cannot close an item or a turn.
The supervisor omits run IDs, source paths and output entries from the labels.

With `ToolProgress`, `mcpServer/startupStatus/updated` produces counts
only for the accepted thread. Early updates replace a server’s last state
before the first display. The process tracks up to 64 thread and server
pairs using server name hashes. It emits at most 16 changing snapshots
and marks partial or suppressed results. Untargeted notifications are
ignored. Startup failures and authentication notices cannot initiate
sign-in, invoke tools or determine the turn outcome.

With stable `ToolProgress`, chat also subscribes to `skills/changed`.
The empty object signals stale catalog data. The client shows one
refresh reminder per process on an accepted turn. Inspection clients
opt out. The notice does not trigger a lookup or run a skill.

Stable chat sessions with `ToolProgress` accept
`remoteControl/status/changed`. The bridge validates the notification
and keeps only a fixed status label. Inspection sessions opt out.
Before a turn is accepted, newer states replace earlier ones. Initial
disabled status and consecutive duplicates stay silent. After eight
displayed transitions per process, a further change produces one
suppression notice. These labels grant no access, initiate no connections
and carry no thread, execution location or completion evidence.

With `ToolProgress`, the bridge displays the unstable 0.144.1
`item/autoApprovalReview/started` and `item/autoApprovalReview/completed`
notifications for the active thread and turn. It numbers reviews by first
observation and matches the review ID, start time, optional target and
action digest. Multiple reviews can share a target. Completion requires
the agent decision source and can arrive without a start. Repeated statuses
are suppressed. Conflicting outcomes, changed bindings or more than 128
distinct reviews in one turn disconnect the stream. No review updates
the pending user decision, tool result or terminal turn status.

With `ToolProgress`, the stable client subscribes to `warning`. A session
warning waits for the first accepted turn. A targeted warning requires
the active thread. A `guardianWarning` requires the active thread even
when ordinary warnings have no target. A `windows/worldWritableWarning`
belongs to the process and can arrive at startup. The bridge preserves
only the warning category and emits each label at most once per process.
It omits messages and sample paths and makes no approval decisions.
Stable chat with `ToolProgress` accepts `windowsSandbox/setupCompleted`
as a passive report. It keeps only the latest startup outcome until the
first accepted turn and emits each outcome at most once per process.
Mode and error text stay private. The bridge never starts setup or
infers readiness from a completion report.

An `error` needs the active thread and turn. Only fixed categories and
a positive provider retry indication appear in chat. Repeated identical
labels in a turn are suppressed. All events still count against the
existing error limit and pass through the audit path. The supervisor
does not start another request or infer the outcome from a notice.
The transient sign-in reminder accepts an explicit `unauthorized` category
or a numeric HTTP 401 in a recognized connection, stream or attempt error.
It does not inspect diagnostic prose, change audit classification, perform
authentication or relax the idle continuation check.

On the stable wire, `configWarning` and `deprecationNotice` are passive
process notices. With `ToolProgress`, the first notice of each kind shows
a fixed reminder to check local settings. Startup notices wait for the
first accepted turn. The supervisor retains no summary, details, file path
or location. Inspections and thread actions validate these notices silently.

For a matching reasoning item, the first nonempty content or summary delta
or a summary part announcement produces one `Reasoning in progress` label
with `ToolProgress`. The bridge omits private content and summary text.
The label does not represent an assistant reply or count toward usage.

The same projection labels `contextCompaction` item start and completion.
The deprecated `thread/compacted` notice requires the matching active thread
and turn. It provides a fallback completion label once per turn when no
compaction item has started or completed. It cannot close an active item.

For writable prompts the bridge enables `GoalProgress`. A matching
`thread/goal/updated` emits a fixed status label through the tool stream.
Only changes within an active turn are shown. A matching
`thread/goal/cleared` follows a reported goal in the same turn. Idle resume
notifications do not create transcript entries. Neither event contributes
to usage, confirms turn completion or enables the native goals feature.

The Agents launcher disables `multi_agent` and `multi_agent_v2` for both
read-only and writable sessions, including resumed threads. Delegate through
Agents so each worker has a separate access decision and usage record.
If Codex nevertheless reports native subagent activity for the active
thread and turn, the bridge disconnects with an unknown outcome. Check
the original thread and workspace before retrying. The diagnostic omits
child thread IDs, prompts and reports. No worker is imported or resumed.

Interactive turns use Codex's workspace-write sandbox with network disabled,
user-reviewed approvals, and the workspace as the writable root. The approval
control shows the exact command and working directory or the complete bounded
patch. A file approval refers to the latest complete changes on its
matching file item. If the request also supplies a nonempty patch, the
bridge declines it because it cannot verify which version would run.
The bridge sends the validated request reason as `approval_kind`
and sets `denial_ends_turn` to true. Declining ends this supervised turn and
can prevent saving a continuation. When Codex also offers to save a matching rule, the bridge discards
that alternative and can return only a one-time decision. Missing scope and permission-profile
requests are automatically declined. For `item/permissions/requestApproval`
the supervisor returns an empty permissions object. A confirmed automatic
denial identifies the type of request without exposing the reason or paths.
Cancellation and transport failures do not confirm a denial. Read-only
turns require Codex CLI 0.144.1. The adapter checks effective configuration and
native thread policy before dispatch. It requests a read-only sandbox, disables
network access, denies escalation, and rejects any configured enabled MCP
servers. Hooks, plugins, apps, web search, and subagents are disabled for this
mode. Codex model traffic and normal session storage still use the installed CLI.

The bridge accepts one JSONL start request with `v`, `op`, and `prompt`, plus
optional `thread`, `model`, `reasoning`, `read_only`, and `state_dir`. Subsequent lines can
request `cancel`, `steer` with `text`, or `decision` with `id` and `allow`. Output
uses `thread`, `delta`, `tool`, `approval`, `decision_received`, `usage`, and
`done` messages. The decision receipt confirms that the supervisor delivered
the correlated response. One `done` terminates every request. For prompts
and reviews, the bridge announces the native thread after writing the
complete start frame and before publishing turn output. A rejected write
does not establish a thread binding. A write alone does not prove that
the turn completed or the thread is safe to resume.

For manual context compaction, use a dedicated request on an existing
verified idle thread. Ask the user before sending. This action can contact
the provider, incur usage and retain earlier input. It does not delete chat
history or guarantee token savings.

```json
{"v":1,"op":"compact","thread":"<native id>","state_dir":"<absolute state directory>","read_only":false,"confirm_provider":true}
```

Use the original policy. Optional `model` and `reasoning` must match the
saved claim. Only cancellation is available during this operation. The
adapter submits `thread/compact/start` without a prompt and waits for a
matching compaction item and completed turn. The final success frame
confirms the thread ID only after saving verified idle state. Check for
a missing thread ID or a continuation warning before resuming. A failure
can leave the native thread in a system error state, preventing reuse.
The CLI can replay a context estimate after compaction. The adapter
excludes these estimates from model usage receipts.

An isolated prompt-only review may include `output_schema` as a JSON string
on a fresh read-only `start` request. The caller must enable both
`DOCKPIPE_AGENTS_PROMPT_ONLY=1` and `DOCKPIPE_REVIEW_EPHEMERAL=1`. The
request can include the prompt, reasoning effort and state directory.
The resolver accepts up to 12,288 bytes of JSON with an object root and
`additionalProperties` set to false. It passes the decoded object as
`outputSchema` on the stable App Server `turn/start`. The schema stays
out of ordinary conversations, native review operations and recovery
records. The consumer must validate the actual response independently.

During a structured prompt turn, a response message may start while one
reasoning item remains open. Both items need distinct IDs on the same
thread and turn. They may finish in either order. The resolver requires
both completions before accepting success. Reasoning progress contributes
no answer text. Other overlapping starts remain invalid.

If the resolver rejects a notification for ordering, its unknown outcome
can include the notification and active item categories. These names come
from a fixed list. No message content or item IDs enter that diagnostic.
An unknown outcome does not authorize replay of the request.

For a native review, send `read_only: true` and exactly one `review` object
on the start line. The required `prompt` describes the request in local
history. Only the structured target is sent to `review/start`. Codex runs
the review inline by default on the selected read-only thread. Thread startup and
resume set `review_model` and `model_reasoning_effort` from the selected
model and effort so an inherited review model cannot silently replace it.

| Review target | Required object fields |
| --- | --- |
| Working tree including untracked files | `type: "uncommittedChanges"` |
| Base branch | `type: "baseBranch"`, `branch` (up to 128 ASCII bytes, conservative Git names) |
| Single commit | `type: "commit"`, `sha` (40 or 64 lowercase hexadecimal characters) |
| Custom | `type: "custom"`, `instructions` (printable UTF-8, LF and tabs, up to 8192 bytes) |

Branch and commit targets require a Git checkout. The bridge checks for
a worktree marker before starting Codex. Codex resolves the requested ref
at runtime, so a missing or changed ref can still prevent completion.

Review cannot include attachments, a terminal preview, steering or
interactive decisions. Use `cancel` to interrupt. Inline reviews accept
only a reply naming the selected thread. The supervisor emits the completed review
text once, ignoring the private draft and the repeated rollout message.
The first `thread` event is provisional. A successful review repeats the ID
on `done.thread` only after publishing a verified continuation. If the
review fails or the confirmation is missing, do not create a new binding.
For detached delivery, put `"delivery": "detached"` inside `review`.
Provide `fork_thread` with the exact read-only parent and `fork_attempt`
with a fresh 64-character lowercase hex token. Omit `thread` and
`fork_point`. The bridge sends the delivery mode separately from the
target. It releases the parent reservation before announcing the child.
Use `recover_fork` to verify an interrupted local receipt without sending
the review again.

Review launches request `turn/started`
to correlate Codex's separate interrupt ID. An early Stop waits within
the cancellation deadline for this ID. Only an acknowledged interruption
and the original review turn's interrupted event confirm cancellation.

At the Go supervisor boundary, `DetachedReviewLauncher` pins a fresh
read-only process to the parent's workspace, model, provider and reasoning
effort. Hold the verified idle parent reservation through
`StartDetachedReviewWithClaim` and allocate separate child evidence. The
supervisor verifies the parent's saved state, current workspace membership,
server configuration and resumed read-only policy before dispatch. Only
a distinct child ID from the reply reaches the thread callback. A failed
or interrupted request can still leave a child in provider history.
Never replace the parent binding or treat a provisional ID as a saved
continuation.

For an active turn, `image_steer` supports a JSONL control containing exactly
`op` set to `steer_images`, nonblank `text` up to 4096 UTF-8 bytes and an
`images` array of one to four data URLs. The entire control must fit in
1 MiB. The bridge applies the same decoded image limits and model checks as
the initial prompt. It requests `turn/steer` with the current thread ID and
expected turn ID. A rejected image instruction is never resent as text.
The host records unconfirmed delivery and no attachment bytes. Codex can
retain the images in its own history.

A start request with the required text prompt may include one `image` or an
`images` array of two to four attachments. Send only one of those fields.
Each attachment is a canonical `data:image/png;base64,...` or
`data:image/jpeg;base64,...` URL with dimensions up to 4096 × 4096. The
combined limit is 512 KiB decoded and 16,777,216 pixels. The selected model
must advertise image and text input. Codex receives the attachments in array
order. The resolver never fetches URLs or reads an attachment path. Codex may
retain content in its own native thread.

Agents limits the complete JSONL start request to 1 MiB for either form.
Direct adapter clients have the same 1 MiB limit for `images` and the
existing 2 MiB frame limit for `image`.

A provider-reported `declined` completion for a command or file change
appears as **Declined** in tool progress. The turn can continue and its
final status is reported separately. An explicit denial of an Agents
approval marked `denial_ends_turn` still ends the supervised turn.

Set `terminal_output` to true on start to receive `terminal` events with
bounded plain text. The bridge emits command output deltas or, if no output
streamed, the completed command's aggregate. CRLF counts as one line break
even across output deltas. Standalone carriage returns start new lines so
progress updates remain readable. The preview includes lifecycle labels and
the exit code when available. The preview stops at 64 KiB per turn plus a
truncation marker. These events may contain private data. They bypass the
supervisor audit and recovery stores. No command input is accepted through
this channel. Usage events include the last call's reported `cached_input`
and `reasoning_output` when available. A positive `modelContextWindow`
provides the optional `context_window` in tokens. For fresh threads only, `run_tokens`
reports the cumulative thread input plus output across model calls.
If a later update has only a total without an input and output breakdown,
the bridge repeats the last call counters without `run_tokens` or
`context_window` to clear both values. Without a prior breakdown, usage
remains unknown. Resumed and forked threads omit `run_tokens` because
their totals can include earlier turns.

A writable turn can also emit a non-secret `question` with an opaque `id`,
`text` and `options`. Reply once with `op: "answer"`, the matching `id` and
either a listed `choice` ID or, when the list is empty, nonblank `text` up to
4096 UTF-8 bytes. The `answer_received` event acknowledges dispatch.

For native user-input choices, a label that would lose whitespace or
nonprinting characters appears with a **Quoted** prefix. The quoted value
uses Go string escapes and displays each ordinary space as `\u0020`. A
literal label beginning with the reserved prefix is quoted too. The
opaque option ID still selects the exact original text. Choices differing
only in spacing can appear together when their displayed labels differ.
Exact duplicate answers remain invalid. A quoted label
that exceeds 128 bytes or collides ignoring case cannot be offered.

A writable turn can use the same single-choice exchange for
`mcpServer/elicitation/request`. The active MCP tool, server, thread and
turn must match. The form must contain one to eight required or optional fields using
single or multiple selections from string enums, Booleans or bounded integers without extra constraints or
non-null metadata. The optional top-level `$schema` in `requestedSchema`
can be null or one of these exact identifiers.

- `https://json-schema.org/draft/2020-12/schema`
- `https://json-schema.org/draft/2019-09/schema`
- `http://json-schema.org/draft-07/schema#`

The resolver compares these strings locally and never retrieves a schema.
The same field and answer limits apply to all three. Unknown declarations,
references and other extra keywords remain unsupported.

For multiple fields the host presents every complete
combination as one JSON object. The entire form must fit in 14 combinations
and each option label must fit in 128 UTF-8 bytes. An oversized form is
rejected before review. Each optional field adds an omission choice, which
leaves its key out of the answer. Required fields appear in request order,
followed by optional fields sorted by name. An absent, null or empty
`required` list makes every field optional. Only an explicit selection of
**Accept with no fields** sends an empty object with action `accept`.
Field defaults appear as unselected suggestions. Each must match an offered
value of the same JSON type. Array defaults must follow declaration order.
Integer defaults use the same exact decimal rules as the bounds. Null,
duplicate and out-of-range defaults are rejected. Suggestions count toward
the question length and never populate omitted fields.
String choices support either `enum` or `oneOf` entries containing exactly
a string `const` and a printable, normalized `title` of up to 128 UTF-8 bytes.
For an `enum`, a legacy `enumNames` list must supply one title per value
in the same order. Agents displays optional field titles and descriptions
separately from choice labels. Each must meet the same printable, normalized
128-byte limit. The prompt lists server titles by field and value. The complete question
including this mapping must fit in 512 UTF-8 bytes. Only the selected
constant goes into the answer for that field. Titles are untrusted display text.
For an array, use `items` with `type: string` and `enum`, or `items` with
titled `anyOf` entries. Agents offers subsets of up to 14 distinct declared
values, ordered by selection size and then by server order. The inclusive
`minItems` and `maxItems` bounds default to zero and the number of choices.
An empty array sends the key with `[]`. Omitting the key is a separate
choice for optional fields. The same whole-form limit applies.
Boolean choices send JSON `false` or `true` with action `accept`. An enum
choice named `false` remains a string. For `integer`, both inclusive bounds
are required. They must be written as decimal integers or decimals with
only zeros after the point, between −9007199254740991 and 9007199254740991.
The review includes every integer in ascending order. Answers use JSON
integers. Unbounded ranges, exponents and general `number` fields are unsupported.
The message must
be printable, normalized and at most 200 UTF-8 bytes. Server, tool, field
and up to 14 distinct string values use 1–64 ASCII letters, digits, underscores,
dots or hyphens without a leading dot or hyphen. The host displays the
server and tool before the untrusted message. The first two options
decline or cancel without content. Other options identify the exact value
sent back to the server. A host must never preselect an answer.
Uncorrelated requests, URL mode and unsupported shapes fail closed.

For a writable turn, a host can also request `question_forms: true` on
`start`. A batch of two to eight questions arrives as one `question`
with a request `id` and ordered `fields`. A single choice question that
allows a custom answer also uses this form. Each field has its own opaque
`id`, a header, question text and options. Return a single `answer` with
the request ID and an ordered `answers` list. Each entry must have the
matching field ID and either a listed choice ID or text as above.
A choice field permits free text only when it has `allow_other: true`.
The bridge checks the entire form before mapping it to one native reply.
Question and option identifiers from Codex stay inside the supervisor.
A host without form support never receives a partial batch.

Secret prompts are unsupported. Stopping an unanswered question withdraws
the local prompt and requests `turn/interrupt` for the active thread and
turn. The adapter sends no answer. Codex may forward a cancellation to
an MCP tool. A matching `serverRequest/resolved` can retire this question
once, before or after the interrupted turn notification. Neither that
event nor the interrupt acknowledgement establishes
cancellation without the correlated interrupted terminal event. An answer
already in flight retains its bounded delivery and resolution checks.

The adapter respects the
native configuration. In Codex CLI 0.144.1, `codex features list` reports
`default_mode_request_user_input` under development and off by default.

Structured plan previews use a `Plan update v1` heading and one line per step. An optional
`Explanation` line separates the steps from the remaining literal text. Older
unversioned updates are displayed literally. With stable wire and tool
progress enabled, a completed plan item uses the same literal preview.
The supervisor checks delta correlation. The first nonempty experimental
fragment per plan emits a single `Drafting plan` tool event. Fragment text
is discarded. A failed plan emits `Plan failed`. Only the completed text
appears in the preview. The preview including its heading must fit
within 8 KiB. Empty, oversized or invalid text produces an unavailable notice.
Failed items produce no preview. The model catalog advertises
`high` as the adapter's default effort through `agents-provider.json`.

## Native thread forks

The `thread_fork` capability accepts `fork_thread` on an ordinary lead text
start. Its value is the native parent ID. The request cannot also contain
`thread`, skill, image, review or terminal-output fields. Workers cannot use
this operation. A fork sends the supplied prompt once to a new native child.
Failure never falls back to starting or resuming another thread.

The parent must have a verified idle continuation in the same workspace and
the same access mode. Explicit model and reasoning selections must match its
saved policy. The bridge holds the parent's continuation lock while checking
the durable evidence and active provider catalog, reading bounded parent
metadata and calling `thread/fork`. It releases the lock without consuming
the parent's continuation on either success or failure. The parent remains
available for its own later resume.

To branch earlier, inspect `fork_points` for the selected parent. The
read-only projection uses the normal 1 MiB history read limit. It exposes
completed turns with a short text excerpt and an opaque selection bound to
the workspace, thread and history. Supply that ID as `fork_point` with
`fork_thread`. The bridge rechecks the idle parent and history under the
parent lock, passes the inclusive `lastTurnId` to Codex and verifies the
ordered child turn IDs against the exact prefix before sending a prompt.
If the selection is stale, inspect again. Omitting `fork_point` keeps the
original latest-history behavior.

A fork reply may include up to 4,096 copied turn IDs within the existing
frame limits. Before the first live turn, one restored usage notification
may match any of these IDs. It does not count toward child usage. A later
interrupted turn may have no usage of its own.

The child uses fresh supervision evidence and continuation state. Its native
ID must differ from the parent's. The initial `thread` event is provisional.
Bind the child only when `done` reports success with the same child ID after
its continuation has been published. An unknown or failed attempt must not
automatically replay the prompt or adopt the parent as the child.

The `fork_recovery` capability accepts an optional `fork_attempt` on the fork
start. Generate a new random 64-character lowercase hexadecimal token for each
reviewed attempt. Legacy standalone starts can omit it. A token is single-use
even when setup fails. Its private empty used marker follows the retention
policy of stable continuation lock files.

After native success and verified idle shutdown, the bridge prepares a bounded
private receipt before promoting the child continuation. It binds the token,
workspace, parent, access mode and child to the exact claim and supervision
evidence. It stores no prompt, attachment or provider response. The receipt
lives in that attempt's evidence directory and retires with the generation.

If the host loses the final receipt, send `recover_fork` with exactly `v: 1`,
`op: "recover_fork"`, `state_dir`, `fork_attempt`, `fork_thread` and `read_only`.
This local operation starts no provider and replays no prompt. It requires
Python and Go but works with the Codex CLI absent from `PATH`. A matching
published child returns one `done` with `status: "success"`, `id` equal to the
attempt token and `thread` equal to the child. All other cases return failure
without a child acknowledgment. A prepared or staged-only claim cannot recover.
Recovery remains available while the exact published generation exists,
including after a long offline period. Consuming or advancing that continuation
makes the old receipt unusable.

## Provider thread changes

The `thread_actions` capability adds an explicit `thread_action` request
for a reviewed provider operation. It starts a separate App Server with the
inspection launch restrictions. It does not start a model turn, adopt a
continuation, edit local chats or enable writes through `inspect`.

Use the exact native `thread` ID and the complete displayed `expected` row
returned by `threads` for `rename` or `archive`, or by `archived_threads`
for `restore`. Repeat the page's title `search` and input `cursor` if used.
Archive also requires the `archive_descendants` capability and explicit
`"include_descendants": true` consent. Codex can archive eligible spawned
descendants even outside the selected workspace. Only the parent is
individually validated. Restoring it may leave descendants archived.
The bridge rejects this field on any other operation.

Only `rename` accepts a new `name`, up to 256 printable UTF-8 bytes, with
single spaces between words and no leading or trailing spaces.

```json
{
  "v": 1,
  "op": "thread_action",
  "action": "rename",
  "thread": "example-thread-id",
  "expected": "Orchard\n2025-01-01T00:00:00Z",
  "name": "Orchard review"
}
```

The adapter rechecks the reviewed row on that page and reads the thread's
identity, workspace and status before making a single request. It requires
an idle or unloaded thread. This check cannot lock out clients using a
different App Server. Close other sessions using the thread first.

Success requires the native RPC reply and matching notification. The only
output is a `done` event. On success its `id` is the action and `thread`
matches the request. A lost acknowledgement, timeout or interruption can
leave the change unconfirmed. Refresh the provider list before deciding
what to do next. The bridge does not retry a change. A confirmed change
retains its success receipt even if child shutdown is uncertain. The bridge
then exits nonzero to signal the cleanup problem.

## Provider inspection

Agents can explicitly send `{"v":1,"op":"inspect","section":"models"}` in the
workspace. The adapter emits `option` events with `id` and `text`, then one
`done` event. Model options also carry the advertised `efforts`. Inspection
accepts `state_dir` for transport compatibility and leaves continuation state
untouched.

| Section | Projected information |
| --- | --- |
| `models` | Visible model IDs, default marker, input types and advertised reasoning efforts |
| `hooks` | Read-only `hooks/list` for the exact workspace. One summary with warning and error counts and up to 63 hooks. Reports event, handler type, source, enabled and managed state, trust and timeout. Rejects oversized snapshots. Omits paths, commands, matchers, identifiers and raw diagnostics. |
| `feature_flags` | Feature keys, stage, current and default settings from `experimentalFeature/list` without a thread ID. Requires a complete response of up to 256 flags. Omits descriptions, display names and announcements. |
| `windows_readiness` | Read-only `windowsSandbox/readiness`. Only ready, not configured or update required. Codex returns not configured on other platforms. The check does not start setup or establish a thread’s effective policy. |
| `permission_profiles` | Workspace profile identifiers and selection eligibility from `permissionProfile/list`. Only complete lists of up to 64 profiles with supported IDs are shown. Descriptions and policy contents are omitted. |
| `config_requirements` | Selected managed approval, sandbox, web search, hooks, remote control, appshot and residency requirements from `configRequirements/read`. Excludes profile names, model rules, feature maps and granular policy details. |
| `model_provider_capabilities` | Provider-wide support for image generation, namespaced tools and web search |
| `account` | Current sign-in status and a recognized ChatGPT plan |
| `usage` | Remaining percentages, reported UTC reset times and recognized limit reasons for default and additional metered quotas, using an existing ChatGPT sign-in |
| `workspace_messages` | Active headlines and announcements for the signed-in ChatGPT workspace |
| `account_tokens` | Account token totals, streaks, longest turn and daily counts from an existing ChatGPT sign-in |
| `skills` | Skill names and enabled state for the current workspace |
| `skill_choices` | Up to 64 enabled, unambiguous choices for a single prompt |
| `mcp` | Configured server names and enabled state from Codex configuration |
| `mcp_resources` | Separately confirmed `mcpServerStatus/list` with `full` detail. Same startup and connection risks as the status check. Returns at most 64 combined resource and template names with server labels and transient row IDs. Rejects pagination, oversized lists and nonprintable or empty names or names exceeding 128 UTF-8 bytes. Omits URI fields and descriptions. |
| `mcp_status` | Explicit `mcpServerStatus/list` with `toolsAndAuthOnly`. This may start configured processes or contact services with existing sign-in information. Request only after confirmation. Returns up to 64 server names, reported authentication and tool counts. Rejects incomplete pages. |
| `plugins` | Configured plugin names and enabled state. Marketplace numbers distinguish same-named plugins within a snapshot. Marketplace names and paths stay private. |
| `threads` | Up to 32 current threads in the exact workspace, newest update first |
| `archived_threads` | Up to 32 archived threads in the exact workspace, newest update first |
| `thread_messages` | Up to 64 recent user and assistant text messages in chronological order |
| `thread_goal` | Current objective, status, tokens, budget, elapsed seconds and last update for one verified workspace thread |
| `search_threads` | Up to eight current thread candidates searched for matching user or assistant text |
| `search_archived_threads` | The same bounded content search over archived thread candidates |
| `search_messages` | Up to 64 matching user and assistant messages in one verified native thread |
| `workspace_files` | Up to 64 ranked file paths in the exact workspace |

The model picker reports unknown inputs when it cannot identify an exact
text-only or text-and-image set. Image acceptance uses the same rule at
dispatch. A separate `modelProvider/capabilities/read` request requires
three explicit boolean flags. These flags describe the configured provider
and do not change the selected model, tool access or workspace policy.

Only the `hooks` inspection inherits the configured hooks feature setting.
It requests metadata without starting a thread or enabling plugins. Other
inspections and read-only workers keep hooks disabled.

The `thread_goal` inspection requires one `thread` ID and inherits the
native goals feature setting. It cannot enable a disabled feature.
Other inspections and read-only workers keep goals disabled. Metadata-only
`thread/read` calls check the selected thread and exact workspace before
and after `thread/goal/get`. A null goal produces no options. A complete
preview must fit in one 4,096-byte option. The bridge rejects ambiguous
or oversized replies and never loads turns, resumes work or alters goals
during this inspection.

The separate Go supervisor API `ApplyThreadGoalChange` uses the same goals
feature setting on Codex 0.144.1. A change requires the exact goal preview
or an empty expectation for creation. It checks the inactive workspace
thread and compares the current preview before writing. You can save a paused
objective (up to 3,072 UTF-8 bytes), pause a goal or mark it complete.
Clearing is disabled because the provider accepts only a thread ID and
cannot condition deletion on the goal that was reviewed.
An omitted budget keeps the previous value.
Removal sends null. A new budget must be positive.

After explicit confirmation, the JSONL bridge accepts one dedicated
`goal_change` frame with a maximum encoded size of 48 KiB. This example
creates a paused goal on a verified thread that had no goal at inspection.

```json
{"v":1,"op":"goal_change","thread":"<thread ID>","action":"save_paused","expected":"","objective":"Review fruit notes","budget_action":"set","token_budget":800,"confirm_goal":true}
```

For existing goals, use the exact `thread_goal` option text as `expected`.
Only `save_paused` takes an objective and optional budget controls. Omit
both budget fields to retain the current limit. For removal, send
`budget_action` as `remove` without `token_budget`. For `pause` or `complete`,
omit the objective and both budget fields. An accepted change
returns a single successful `done` with the matching `thread` and the
action in `id`. The receipt excludes the objective.

The reply, matching notification, fresh goal read and final workspace
check must all agree. An uncertain result needs a new inspection before
any further change. The native API cannot atomically compare and write
or exclude activity in another app. These operations do not activate
a goal or resume its conversation.

An explicit `workspace_messages` inspection checks `account/read` without
requesting a refresh, then calls `account/workspaceMessages/read` without
parameters for an existing ChatGPT sign-in. This can contact the account
service. The bridge accepts up to 64 messages and 4096 UTF-8 bytes per
labeled message. It omits archived messages, account details and native
IDs. A disabled feature and an empty snapshot have distinct descriptions.

An explicit `account_tokens` request checks sign-in with `account/read` and
then calls `account/usage/read` without parameters. This can contact the
account service. The bridge omits missing metrics and groups up to 4,032
distinct daily entries into options of 64 dates each, newest first.
Malformed, repeated or oversized histories fail as a whole. The result
contains no account identity and has no effect on per-turn accounting.

On ordinary chat starts, the optional `rate_limit_alert` flag enables
`account/rateLimits/updated` during a turn. A recognized limit reason
produces at most one fieldless `rate_limit_reached` event per run.
The bridge drops account data and never infers limits from percentages.

The plugin view uses `config/read` with plugins and remote plugins disabled.
The pinned Codex [plugin processor](https://github.com/openai/codex/blob/rust-v0.144.1/codex-rs/app-server/src/request_processors/plugins.rs)
and [plugin manager](https://github.com/openai/codex/blob/rust-v0.144.1/codex-rs/core-plugins/src/manager.rs)
can schedule bundle synchronization from `plugin/installed` or a local
`plugin/list`. Neither request is part of this lookup. An enabled setting
alone does not establish whether the plugin is installed.

Inspection initializes a dedicated App Server and sends only the reads needed
for the selected section. The bridge bounds response size, row count, and
request time. Account reads disable proactive token refresh. Usage uses the
provider's authenticated rate-limit API. Its snapshot excludes account identifiers,
credit balances, bucket IDs and provider labels. The default quota appears
once. Additional quotas with displayable information are numbered in sorted
key order within the snapshot. Neither the bucket map nor the combined
display may exceed 64 entries. A conflicting default mirror or invalid
window rejects the snapshot. Missing window reset times stay blank.
When supplied, an `individualLimit` must include both amount strings, a
remaining percentage from 0 to 100 and a valid reset timestamp. Only the
reported percentage and UTC reset appear in this row. A malformed
individual limit rejects the snapshot. No amounts are sent to Agents.
Only a reported limit reason produces a notice. A rounded percentage alone
cannot establish why a request failed. MCP connection health, tool execution,
reading resource contents, marketplace inventory and interactive sign-in are outside
this inspection interface. [Codex App Server protocol](https://developers.openai.com/codex/app-server)

For `threads` and `archived_threads`, an optional `search` of up to 256 UTF-8
bytes filters titles with the native substring search. Each option uses the
native thread ID and displays a first-line title or short preview followed by
an RFC3339 UTC timestamp. Lists use the native state database and check the
returned workspace again.

For `thread_messages`, set `thread` to the native thread ID. The adapter
verifies the ID and workspace with a metadata-only read before requesting
history and checks both again on the history reply. Message option IDs
identify the role and position within the returned preview. Text longer
than 4096 UTF-8 bytes is truncated with a marker inside that limit. Thread
browsing uses read-only native requests and the ordinary 1 MiB reply limit.

The `thread_pages` capability adds an optional `next_cursor` on the successful
`done` event of a browsable section. Send it back as `cursor` with the same
section and filters. Cursors use up to 2048 printable ASCII bytes without
spaces. Thread-list cursors come from Codex. History cursors are bound to the
thread ID, workspace and exact returned turns. Each history continuation
returns the preceding page in chronological order. A changed thread history
requires starting again without a cursor.

The `thread_search` capability enables these three content-search sections.
They are intentionally absent from the legacy `inspect` list, preserving
compatibility with clients that recognize only the earlier sections. Each
search requires a nonblank, single-line `search` of up to 256 UTF-8 bytes.
Control characters and directional formatting marks are rejected. Matching is
literal and Unicode case-insensitive, and happens before displayed text is
truncated. Search reads provider history on request and never adopts a thread,
resumes a turn, or writes an Agents continuation claim.

`search_threads` and `search_archived_threads` first list up to eight native
candidates in the exact workspace with the corresponding archive flag and no
native title filter. Every eligible candidate then passes the same scoped
metadata and history reads as `thread_messages`. Each matching thread yields
one option containing its native ID, title, UTC update time, and an excerpt
from its newest matching user or assistant message. The excerpt starts
with the matching message count and the speaker of that newest match.
Repeated occurrences in one message count once. Reasoning, commands, and attachment paths
are excluded. Each page searches only its returned candidates. A failure reading
any candidate stops that page.
The native continuation cursor remains available even when a page has no matches.

For `search_messages`, also supply `thread`. Matching messages are returned in
chronological order, with up to 64 per page. Its history cursor binds the exact
query bytes as well as the thread, workspace, and returned history. Changing
the query or history requires a new first page. Search results can contain
private prompt or response text. They remain transient in the inspection client.

The optional `skill_input` capability adds `{"v":1,"op":"inspect","section":"skill_choices"}`.
This is a fresh `skills/list` lookup for the current workspace. It accepts no
query, thread ID or cursor. At most 256 native entries are scanned. The
adapter returns the display name as `text` and an opaque `id` consisting of
`skill-` followed by 64 lowercase hexadecimal digits. It skips disabled and
ambiguous entries. If Codex reports a skill discovery error, resolve it
before choosing a skill. An unparsed file may shadow the selected name.
The picker omits skill paths and bodies.

Supply one ID as `skill_id` on an ordinary text `start`. With
`multi_skill_input`, send two to four distinct IDs in `skill_ids` instead.
The adapter resolves the whole selection from one refreshed list and
rejects the turn if any entry is unavailable or ambiguous. Images,
review targets and terminal capture cannot accompany this selection. Before
claiming the prompt, the adapter checks the current workspace, name, native
path, scope, description and optional plugin identity against a fresh catalog. A stale selection fails
without binding a new conversation or consuming a saved continuation.
A successful lookup sends the original text followed by one native `skill`
item per selection in the reviewed order in one `turn/start`. Codex resolves the actual instructions. The ID does not pin the
file contents, so select only skills whose current instructions you trust.

The optional `skill_settings` capability exposes profile-wide skill
preferences separately from choosing a skill for one message. Request
`{"v":1,"op":"inspect","section":"skill_settings"}` for up to 64 rows.
In Agents, open **Chat options → Provider catalog → Skill settings**. Only unambiguous
user and repository skills outside plugins are eligible. Review the exact
row and intended state before applying. A path rule can affect every
workspace using that Codex profile and future files at the same path.

After explicit profile confirmation, send a separate `skill_setting`
operation with exactly six fields. For example, substitute the returned
ID and exact text for a currently enabled skill in this disable request.

```json
{"v":1,"op":"skill_setting","id":"<returned id>","expected":"Example · user · Enabled","enabled":false,"confirm_profile":true}
```

Success returns a `done` event containing the same `id` and a `text`
value of `enabled` or `disabled`. Verify both and a clean adapter exit.
An `unknown` outcome must never trigger an automatic retry.

The settings key binds the profile, workspace, name, path, scope and
description. The reviewed text also binds the previous enabled state.
The supervisor reloads the list before writing one path rule and verifies
the result with another reload. Codex can acknowledge an enable while a
name rule keeps the skill disabled. Treat an unconfirmed result as a
possible write and refresh before any new decision. The provider offers
no atomic check against concurrent file replacement or edits to the body.

The optional `workspace_files` capability enables file-path lookup with
`section` set to `workspace_files`. Supply a nonblank, single-line `search`
of up to 256 UTF-8 bytes. Native fuzzy matching ranks filenames and paths.
The request supplies the exact workspace as its only search root. Results
contain IDs such as `file-1` and slash-separated paths relative to that root.
The picker skips results under the workspace root's `bin/.dockpipe/` runtime
directory before assigning result numbers. This filters the ranked provider
response and does not change the provider's search root or result limit.
Directory matches, stale entries, links and filenames unsuitable for portable
display are omitted while valid matches retain their order. For example,
the Unix name `draft:note.md` is omitted. Containment checks take precedence
over display filtering. A path beginning with an ASCII letter followed by a
colon, such as `a:b.md`, is treated as a drive-qualified path even on Unix
and fails the whole lookup. Rooted paths, traversal with either separator
and malformed responses also fail the lookup. This section accepts neither
`thread` nor `cursor`. The adapter queries file
metadata only. Results remain transient in the inspection client.

## Validation

Use the pinned Dockpipe CLI and an explicit Go toolchain to run the package hook.

```sh
DOCKPIPE_BIN="$DOCKPIPE_BIN" GO_BIN=/absolute/path/to/go \
  "$DOCKPIPE_BIN" package test --workdir "$PWD" --only codex-app-server
```

The tests exercise the native protocol and exact correlation, including an
offline subprocess fixture for streaming, steering, approval, cancellation,
read-only rejection, verified-idle continuation, and metadata projection. Live Codex, native sandbox
execution, and platform-specific installation require separate qualification.

The package hook also compiles this resolver into an isolated store. A Python
consumer discovers the installed adapter and speaks JSONL directly, without
Agents or DorkPipe. It builds a deterministic App Server fixture from the
installed Go tests. It checks steering, usage, rejected configuration changes,
exact thread resume, and an unknown outcome after a disconnect. Separate cases
decline a revised patch and interrupt a turn after a simulated approval.
The revised-patch fixture uses a numeric server request ID of zero and a
timestamp, matching the request shape in the [upstream CAS-13 record](https://github.com/Dockpipe-Industries/dorkpipe/blob/19053d471c105c09bcd140dafecea65eaae8d8b5/docs/agents/tasks/codex-app-server-adapter/backlog-cas01-13.md).
The supervisor tests check the explicit zero in both replies and reject
reuse of a denied decision. The installed consumer verifies that the
receipt matches its review, no file appears and a follow-up without a
saved continuation starts neither a replacement thread nor a resumed turn.
This exercises the resolver’s terminal denial policy with an offline peer.
The consumer rediscovers the resolver before each turn. It checks that local
uninstall prevents dispatch, that recompiling the same source restores an
identical archive, and that the original thread resumes with its saved settings.
The tests compare the private state files before and after removal and
reinstallation. They require no Codex installation or credentials.
An independent consumer also attempts to resume with a different thread,
workspace or access mode, while another consumer is streaming, and after
an acknowledged turn disconnects. Fixture markers check that these attempts
neither start a replacement thread nor deliver a follow-up. A failed resume
or a native thread that is still busy leaves the original continuation
available for a later verified idle resume.
The hook also inspects the installed module for external requirements,
replacement modules and toolchain directives. It checks the Go dependency
graph for Linux and Windows on amd64 and macOS on amd64 and arm64.
These checks do not run the bridge on the target operating systems.

## Source provenance

The Go supervisor and neutral session contracts were extracted from tracked
Apache-2.0 sources in DorkPipe at revision
`19053d471c105c09bcd140dafecea65eaae8d8b5`. The standalone adapter owns the
module import paths, stable stdio lifecycle framing, transient activity
projection, fixed native policy selection, and the Agents transport and state
bridge. The extracted suite excludes the upstream opt-in live provider and
SQLite platform tests. [DorkPipe supervisor and tests](https://github.com/Dockpipe-Industries/dorkpipe/tree/19053d471c105c09bcd140dafecea65eaae8d8b5/packages/dorkpipe/lib/appserversupervisor), [DorkPipe session contract and tests](https://github.com/Dockpipe-Industries/dorkpipe/tree/19053d471c105c09bcd140dafecea65eaae8d8b5/packages/dorkpipe/lib/providersession).
