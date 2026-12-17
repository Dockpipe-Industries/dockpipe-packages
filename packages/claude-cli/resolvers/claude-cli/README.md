# Claude CLI chat provider

`claude-cli` is an independent `agents.chat` resolver for Agents. It needs the user's
installed Claude Code and Python 3.10+, and can run with no Codex package or Docker.
It ships source and deterministic fixtures, never a Claude binary or installer.
The existing `agent` package's container-backed `claude` resolver is unchanged.

Install and sign in to Claude Code separately in a terminal. The adapter checks
`claude --version`, required options in `claude --help`, and the JSON result from
`claude auth status` before each turn. It accepts 2.x versions with the required
options and rejects missing or incompatible dependencies before sending a prompt.
If the executable is missing or a probe or turn process cannot start,
the adapter reports that it withheld the prompt. Restore the CLI and
retry explicitly. A failure after launch can leave delivery uncertain.
The version reply must contain one complete version such as `2.1.99` or
`2.1.99 (Claude Code)`. Prerelease and build suffixes are supported.
Conflicting version lines or malformed numbers stop new and resumed turns
before the adapter sends the prompt or thread ID.
Each required option must appear under its complete name in the help text.
If the status command fails or returns invalid JSON or a non-boolean
`loggedIn` value, the adapter cannot verify sign-in. Only an explicit
false value indicates a signed-out CLI. In both cases the adapter withholds
the prompt and omits the status output.
`CLAUDE_CLI_BIN` may select an absolute installed executable outside the workspace.
The adapter resolves and launches its canonical target, so changing a workspace
alias after dependency selection cannot redirect later probes or the turn. Authentication,
settings, native conversation storage and credentials remain owned by Claude Code;
this package never copies or emits credentials. Revocation during a turn produces
a failed turn. CLI stderr is deliberately excluded from the host event stream.
Claude Code can encode an API failure as a structured assistant error
followed by a result whose subtype is `success`. The adapter discards the
error content and subsequent assistant and tool output, preserves reported
token counts, and reports failure. If authentication fails during a turn,
the CLI may already have received the prompt. Check `claude auth status`
in a terminal and review what ran before deciding whether to send again.
The installed CLI can retry requests internally within the turn deadline.

The canonical adapter and descriptor live in `resolvers/claude-cli/assets/` so a
compiled resolver carries its runtime sources. Agents starts `python3 adapter.py`
with the selected workspace as the working directory, resolving the script from
the installed assets. Each adapter invocation owns exactly one Claude process
for one turn, plus bounded version/help/auth probes. The model is optional; omitted
models use the provider's configured default. A returned native session ID can be
sent in the next turn's `thread` field to resume. Session recovery depends on
Claude's native storage remaining available under the same user and workspace.
Each reported session ID must satisfy the same format accepted by `thread` on
resume. The adapter rejects conflicting or malformed IDs and a session first
identified after the terminal result. A result may omit `is_error` and
`permission_denials`. When present, they must be a boolean and an array,
respectively. Further conversation events after the result fail the turn
without displaying the late content.

The protocol is one JSON object per line. Start with:

```json
{"v":1,"op":"start","prompt":"Explain this project","model":"sonnet","read_only":false}
```

The optional `reasoning` field accepts `low`, `medium`, `high`, `xhigh` or
`max`. For an explicit choice the adapter checks the installed CLI's help
and passes `--effort` only if the CLI advertises that level. Otherwise the
turn fails before dispatch. Omit the field to keep the CLI default.
The selected model determines how the request is handled.

The optional `thread` resumes a native conversation. `state_dir` is accepted for
Agents protocol compatibility and unused because Claude owns its session store.
Keep stdin open while a turn runs. Send `{"op":"cancel"}` or close stdin to cancel.
Signals also cancel. No approval or arbitrary command operation is accepted.

The resolver does not advertise `steer`. Claude Code's
[structured input mode](https://code.claude.com/docs/en/cli-reference)
accepts multiple user messages. With Claude Code 2.1.195 and a local
synthetic endpoint, a second message supplied while the first reply was
pending produced a second request and a second terminal result. That
follow-up requires its own turn and can incur additional usage. Cancel or
finish the current turn before explicitly requesting another.

Output consists of `thread`, `delta`, `tool`, `usage` and exactly one final `done`
event with `success`, `failure`, `cancelled` or `unknown` status. Tool events carry
a short tool name and exclude inputs and outputs. For up to 512 distinct
calls per turn, Agents pairs a request and its first result by parent and
call ID. Explicit error flags give Failed or Completed. A result without a
boolean flag gives Result received. Untracked requests show only the name.
Tool failures are separate from the final turn status.
Only top-level assistant text and text deltas form the reply. Text associated
with a parent tool call stays out of the reply and worker synthesis. Nested
tool names and outcomes still use their own parent and call IDs for pairing.
A nested message cannot suppress or duplicate a top-level reply.

Empty text fragments produce no delta. Spaces and line breaks are preserved.
Long replies are split at Unicode character boundaries to fit the Agents
256 KiB event limit after JSON escaping. Each fragment still counts toward
the host's total byte and event limits.
If streaming produced only empty fragments, the complete assistant message
can still supply the reply. A turn without reply text still requires session,
terminal result and process exit evidence.

The final Claude result reports
[three input categories](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).
The adapter adds `cache_read_input_tokens` and `cache_creation_input_tokens`
when present to `input_tokens`. It exposes cache reads as a `cached_input`
subset. The combined input plus `output_tokens` becomes `run_tokens`
when it fits a signed 64-bit integer. When both counts are
available, the adapter includes a valid numeric `total_cost_usd` estimate as
`cost_usd_micros`, rounded to the nearest millionth of a dollar with ties rounded
up. Missing, negative, nonfinite or out-of-range estimates are omitted. A zero
amount is distinct from missing data. The estimate may differ from actual
charges. An exit without a provider result is
`unknown`, never successful. A provider error or permission denial fails clearly.
Malformed frames and frames larger than one MiB fail without forwarding their
contents. Pipe reads use a whole-turn buffer bounded to 8 MiB and 50,000 frames;
exceeding either limit fails explicitly. Reader faults and budget failures are
recorded separately from pending frames, so host speed or an expired EOF timer
cannot turn a known stream-limit failure into an unknown outcome. The reader does not wait for host
delivery to free frame slots, so a slow host cannot prevent clean EOF observation.
The separate host writer applies output backpressure. If the host stops
reading, the adapter stops the child and abandons stalled delivery after a
bounded period without write progress. Terminal delivery requires an open, draining
host. Turn processing and ordinary event enqueueing share one five-minute deadline
that starts after dependency probes complete; each metadata probe has a separate
five-second limit. Cleanup and final delivery can extend beyond the turn deadline.
Final delivery has its own two-second absolute budget, including queued events.
If any event is dropped, final delivery is truncated, or the host stops consuming
output, the adapter
exits nonzero after child cleanup; a partial transcript is not a successful
transport result.
The host write-idle limit remains independent of both budgets.
A successful direct-child exit is insufficient to confirm completion: the adapter
drains the reader through stdout EOF, including buffered trailing records. The
reader timestamps clean EOF independently of queue consumption. A dedicated
process observer runs independently of host event delivery and owns the
inherited-pipe containment deadline. Its exit timestamp is conservatively
anchored to the last confirmed-alive observation, rather than a later host-loop
poll; a timing boundary may therefore fail closed slightly early. When EOF was
observed within its budget, buffered records continue validation under the turn
deadline even if host delivery is slower. If an
inherited pipe prevents EOF for two seconds after child exit, the outcome is
`unknown` and the owned process group is cleaned up. This EOF deadline applies
even when a descendant continues producing records. A reader fault also yields
`unknown`; it is never treated as clean EOF. Cancellation remains active while
waiting for the child to exit after EOF. Prompts must encode as strict UTF-8
before any probe or turn process starts.

Permissions remain in Claude Code. The adapter explicitly uses `--permission-mode
default`, without bypass flags or auto-approved tool lists. Existing provider and
managed permission rules still apply. Every turn requires `--disallowedTools`
and excludes Agent, Task, TeamCreate, TeamDelete, SendMessage and Workflow
so provider-native delegation cannot bypass Agents worker review. This
restriction applies to the named tools, including on resume. It does not
isolate shell commands or third-party extensions.
Permission requests cannot be approved by
this JSONL protocol; use the provider terminal to resolve a denied request and
retry. With `read_only:true`, the adapter requires safe mode, disables built-in
tools, restricts MCP configuration to an empty selection and explicitly denies
MCP tools. This is a tool prohibition, not an operating-system
sandbox: installed CLI customizations, hooks and existing provider configuration
still belong to the user and may run. Do not use it to contain an untrusted CLI.

When launched by Agents on a supported POSIX host, the adapter may inherit
parent-owned group cleanup. This requires `DOCKPIPE_AGENTS_GROUP_OWNER` to match
the adapter's direct parent PID, and the adapter to be both its session leader
and process-group leader. In that mode metadata probes and the native CLI stay
in the adapter's group. The adapter terminates and waits only its direct child;
Agents contains the whole group before reaping its adapter leader, including
when forced Stop kills the adapter itself. An unmatched environment value or
nonleader adapter does not enable this mode. Standalone execution retains the
adapter-owned child groups described below.

POSIX exit checks use `waitid(WNOWAIT)` where supported. On macOS runtimes
without it, a `kqueue` `EVFILT_PROC/NOTE_EXIT` observer registers immediately after
launch, before readers or prompt dispatch. The leader remains unreaped while
stdout is drained. Cleanup sends TERM and KILL before reaping the leader, so the
numeric process-group identity remains reserved during both signals. If neither
observer can be established, the turn is refused before its prompt is sent.
Metadata checks also fail closed without a non-reaping observer. The adapter
checks the output size and encoding while it still owns the leader. Cleanup
can then terminate the group before waiting for the process. Failure to confirm
natural turn exit yields `unknown`, rather than using cleanup's exit status as
completion evidence. Windows terminates the direct CLI child; descendant process
cleanup and native Windows execution still need qualification. No live model
calls are made by the package tests.

Run the package checks with an explicitly pinned Dockpipe binary:

```bash
DOCKPIPE_BIN=/absolute/path/to/dockpipe
"$DOCKPIPE_BIN" package compile resolvers --workdir "$PWD" --from "$PWD/packages/claude-cli" --force
"$DOCKPIPE_BIN" package compile workflows --workdir "$PWD" --from "$PWD/packages/claude-cli" --force
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only claude-cli
```

The fake installed CLI covers streaming, native resume arguments, model selection,
usage, tool labels, permission refusal, signed-out and revoked authentication,
malformed and oversized output, missing executable, unsupported capabilities,
cancellation, EOF, shared post-probe deadlines, reader/writer startup failures,
buffered malformed/duplicate/conflicting records after child exit, descendant-held
stdout, continuous descendant output, reader faults, cancellation after stdout
EOF, invalid Unicode prompts, final delivery bounds, turn timeout and POSIX
signal-before-reap ordering, natural metadata exit without an observer,
observer refusal before prompt dispatch, reader-observed EOF with buffered
records, and emulated macOS kqueue registration and bounded waits. Kqueue
emulation is portable control-flow evidence; native macOS qualification remains
pending. Regression tests also cover more than 32 buffered records with slow
delivery, independent containment during a blocked emit, aborted unobserved
startup descendants, cancellation arriving during a blocking exit poll, and
sticky failure after an event is dropped, canonical executable selection through
retargeted aliases, and allocation failure before process launch, strict inherited-group ownership
guards, and parent containment of the native CLI and its descendant after the
adapter is killed. Fixture success is not live provider
qualification. Authorized live Claude-only chat, interruption,
resume, supported installed versions, macOS/Windows execution and distribution
remain acceptance work; no live credentials or model calls were used here.

CLI behavior follows the provider's [CLI reference](https://code.claude.com/docs/en/cli-reference)
and [programmatic execution guide](https://code.claude.com/docs/en/headless), reviewed
2026-12-12. The guide documents structured output, streaming partial messages,
resume and native permission handling. Capability checks keep an incompatible
local CLI from being treated as a qualified provider.
