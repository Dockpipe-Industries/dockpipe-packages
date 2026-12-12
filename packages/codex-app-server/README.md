# Codex App Server

Install the `codex-app-server` resolver to make the `codex` provider available to
Dockpipe Agents. The resolver advertises the `agents.chat` capability, and Agents
loads `assets/agents-provider.json` from the installed resolver. It requires a
signed-in Codex CLI, Python 3.9 or newer, and Go 1.22 or newer on `PATH`. The
launcher builds the standard-library-only bridge in the user's cache and runs it
in the requested workspace.

The adapter starts one direct Codex App Server stdio session for a turn. It
streams text, validated tool activity, bounded plan and diff previews, token
usage, and exact one-time approval requests. Agents can steer an active turn or cancel it. Closing input requests
cancellation. A cancellation is confirmed by the matching terminal event.
An interrupted transport with an unconfirmed outcome reports `unknown`.

An Agents start request can name a model advertised by Codex, or use the
provider's advertised default. A request can select `low`, `medium`, `high`,
or `xhigh` reasoning when that model advertises the requested effort. With no
explicit effort, the adapter requires the pinned `high` default to be
advertised for the selected model. A native thread can be resumed for a new prompt
when this adapter has verified its idle state in the same workspace and policy.
A turn consumes that prior idle claim before dispatch. The adapter saves a new
claim only after a terminal event, an idle notification, and child shutdown.
It never retries or replays an uncertain prompt. Agents supplies a private
`state_dir` outside the workspace. Standalone use defaults to the user's
Dockpipe configuration directory.

Interactive turns use Codex's workspace-write sandbox with network disabled,
user-reviewed approvals, and the workspace as the writable root. The approval
control shows the exact command and working directory or the complete bounded
patch. Missing scope and permission-profile requests are automatically declined. Read-only
turns require Codex CLI 0.144.1. The adapter checks effective configuration and
native thread policy before dispatch. It requests a read-only sandbox, disables
network access, denies escalation, and rejects any configured enabled MCP
servers. Hooks, plugins, apps, web search, and subagents are disabled for this
mode. Codex model traffic and normal session storage still use the installed CLI.

The bridge accepts one JSONL start request with `v`, `op`, and `prompt`, plus
optional `thread`, `model`, `reasoning`, `read_only`, and `state_dir`. Subsequent lines can
request `cancel`, `steer` with `text`, or `decision` with `id` and `allow`. Output
uses `thread`, `delta`, `tool`, `approval`, `usage`, and `done` messages. One
`done` terminates every request. Provider-native free-form questions leave the
turn outcome unknown.

## Validation

Use the pinned Dockpipe CLI and an explicit Go toolchain to run the package hook.

```sh
GO_BIN=/absolute/path/to/go \
  "$DOCKPIPE_BIN" package test --workdir "$PWD" --only codex-app-server
```

The tests exercise the native protocol and exact correlation, including an
offline subprocess fixture for streaming, steering, approval, cancellation,
read-only rejection, and verified-idle continuation. Live Codex, native sandbox
execution, and platform-specific installation require separate qualification.

## Source provenance

The Go supervisor and neutral session contracts were extracted from tracked
Apache-2.0 sources in DorkPipe at revision
`19053d471c105c09bcd140dafecea65eaae8d8b5`. The standalone adapter owns the
module import paths, stable stdio lifecycle framing, transient activity
projection, fixed native policy selection, and the Agents transport and state
bridge. The extracted suite excludes the upstream opt-in live provider and
SQLite platform tests. [DorkPipe supervisor and tests](https://github.com/Dockpipe-Industries/dorkpipe/tree/19053d471c105c09bcd140dafecea65eaae8d8b5/packages/dorkpipe/lib/appserversupervisor), [DorkPipe session contract and tests](https://github.com/Dockpipe-Industries/dorkpipe/tree/19053d471c105c09bcd140dafecea65eaae8d8b5/packages/dorkpipe/lib/providersession).
