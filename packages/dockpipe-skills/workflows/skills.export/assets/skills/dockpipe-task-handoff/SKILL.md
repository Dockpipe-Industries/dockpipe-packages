---
name: dockpipe-task-handoff
description: Carry an active Dockpipe objective into one fresh task after the user requests a handoff, preserving scope, completed proof, repository state, and the next productive step without replaying chronology or creating new authority.
metadata:
  short-description: Hand off an active objective
---

# Dockpipe Task Handoff

Move an existing objective into one fresh task when the user explicitly requests it. Handoff is
transport only: it preserves authority, scope, evidence, and dirty-tree ownership but never chooses
a new objective or creates execution authority.

## Choose one mode

Every handoff declares this mode:

| Mode | Source state | Fresh task skill |
| --- | --- | --- |
| `continue_objective` | User requested continuation, including after a context-pressure warning | `dockpipe-objective-execution` |

Do not hand off after each objective checkpoint. Do not use handoff to rerank a backlog, invent the
next slice, discard active `done_when` criteria, broaden exclusions, or turn context into authority.

## Capture current state

Re-read the minimum live state needed by the fresh task:

- exact checkout, branch, HEAD, and staged, unstaged, and untracked ownership;
- lifecycle mode, stable objective id, current state, authority status, and next checkpoint;
- `authorized_objective`, `done_when`, invariants, exclusions, and terminal policy;
- completed proof, failed checks, generated artifacts, and protected bytes;
- authorized external actions, current readiness, observed effects, safe retry evidence, and read-back.

Never infer cheap current state from conversation memory. Never copy secrets, private keys, access
tokens, or resolved credentials; carry opaque references and sanitized hashes only.

## Preserve authority

Apply the latest user instructions before preparing the handoff and again on receipt.
Later instructions override conflicting saved steps and earlier permissions.
Remove superseded actions from pending work, retry plans and completion criteria.
Preserve unaffected permissions and limits. If the user cancels the objective,
stop without transferring it.

Preserve effect and retry evidence separately from permission to retry.
A failed preflight or proven zero-effect attempt remains retryable only while
authorized. Read back partial or unknown effects before any authorized retry.

## Write the continuation prompt

Use the common envelope:

```text
Continue directly in the saved checkout: <absolute cwd>. Do not create a worktree unless explicitly requested.

Handoff contract:
mode: continue_objective
transport_authority: user_requested
objective_id: <stable id>
objective_authority: <state>
objective_state: <state>
current_restrictions: <latest user instructions and superseded actions, or none>
context_pressure_signals: <why handoff was offered, or not_applicable>

Persistent goal:
<ownership evidence only: source status, exact stored goal if active, transfer receipt and remaining budget>

Objective contract:
<current authority, authorized objective, remaining done_when, invariants, exclusions, verification and terminal policy>

Anchors and protected state:
<live checkout and ownership evidence>

Completed proof:
<durable facts only>

Pending boundary:
<next authorized checkpoint or none if complete; do not invent a successor>

Receiver budget:
<one first checkpoint; affected-anchor revalidation only; quiet focused proof; reassess before another seam or broad suite>

First action:
Apply the latest user instructions before accepting ownership. Keep all compatible
`current_restrictions`. If cancelled, stop. Remove superseded actions from pending
work, retries and completion criteria before selecting the next step.
Verify ownership using the stored goal and transfer receipt. Execute only the current objective contract.
Keep pull and merge requests in draft.
Require explicit current user authorization for each external review or re-review.
Leave reviewer selection to `dpi-pr-stacks`. If unavailable, follow an explicit
user choice or leave the review pending. Permission to publish or fix findings
does not authorize a review request.
Invoke <specialized skill>, admit durable completed proof, revalidate only affected anchors, and execute the first authorized pending action.

Hard stops:
<unrelated mutation and separate authority boundaries>
```

Apply `dockpipe-token-optimization` when available. Keep one canonical statement per fact and make
the prompt self-contained without replaying chronology. Target 500-900 words unless a protected-state
inventory genuinely requires more. Prefer counts plus a digest and only boundary-relevant paths over
full inventories or per-file hashes.

## Transfer persistent goal ownership

Keep one active owner per objective. Before preparing the prompt, inspect the host's goal
state separately from the conversation. Distinguish an active goal from a paused or terminal
goal, no goal, and unknown state. Never activate an inactive goal or invent one from chat.
An ordinary handoff without a persistent goal still follows the existing delivery rules.

For an active goal, keep the exact stored goal as ownership evidence. Use only
current permissions, completion criteria, stop conditions and remaining budget
for execution. Include these steps in the continuation prompt before work begins:

1. Verify the source released ownership using the transfer receipt or confirmed pause in
   the prompt. Inspect the receiving task's own goal state before creating anything.
   Before transfer or activation, stop if the host would enforce a superseded step.
2. Keep a matching active goal. If absent, create the transferred goal once using the
   current objective contract. Never overwrite a different goal, restart a paused goal or reset a budget.
3. Read back the receiver's active goal and verify the current objective and limits.
   If ownership is uncertain or the host cannot preserve the constraints, stop and report the
   specific action needed. Never start a second execution loop.

Check that the host can preserve the current contract before releasing the source.
Prefer an atomic host transfer when available. Otherwise, after preparing the prompt and
checking the delivery route, pause only the matching source goal when authorized and verify
the paused state before dispatch. Record that result in the prompt. If the host requires
an explicit pause request and the user has only requested a handoff, explain the requirement
and obtain that instruction before dispatch. If goal controls are missing, give the manual
step needed to release ownership before the receiver starts. Never mark the goal
complete or blocked to silence the source. A task ID alone does not prove goal activation.

If delivery fails after a pause, report the paused goal and preserve the prompt for recovery.
If creation is uncertain, reconcile the original request before any retry. Never create a
replacement task or resume the source while another owner may exist.

## Claude handoff

For Claude, use manual transport instead of the task creation steps below.
Return one complete continuation prompt in a fenced text block. Ask the user to
paste it into a fresh Claude chat in the same project and saved checkout. State
that no chat was created. Do not call task creation tools or create a worktree.
Carry the same receiver requirements and stop after returning the prompt.

## Set the receiver contract

The user request authorizes creation of exactly one fresh task for this handoff. It does not impose
a permanent transport limit on the objective or authorize automatic future handoffs. A later
handoff requires another user request.

Require the fresh task to execute the pending boundary before expanding. Completed proof is
admitted, not replayed; only drift, new failure evidence, or a direct dependency of the pending
checkpoint justifies reopening it.

## Create and stop on hosts other than Claude

- When the user explicitly requests handoff or continuation, create one fresh task without a second confirmation.
- Use the host-native task capability, the same project and saved checkout, and no worktree unless requested.
- Preserve the source thread's reasoning effort unless the user requests a different effort.
  Read the source metadata with `read_thread` and `includeTurns: false`. Pass its `reasoningEffort`
  explicitly as the `thinking` argument to `create_thread`. A user override takes precedence.
  If the source effort is unavailable or unsupported and there is no override, use `thinking: "medium"`
  when supported and report the fallback. Never raise effort automatically for a handoff.
- Before concluding no task capability exists, check the current tool list for a host-native session/task-spawn tool. That is the host-native task capability this skill means, not a separate external API.
- After successful creation, report the new task and any verified source goal status, then stop.
  Do not poll the receiver, relay its progress, duplicate work or start a monitoring automation.
  If the old task wakes again, honor the recorded transfer and leave execution to the receiver.
- Only if no such tool is present after checking, return the exact paste-ready prompt and state that it was not created.

Never invoke the fresh task's execution skill in the old task. Never create more than one task from
one user request. Never claim that ephemeral browser or agent-local state will survive task
transport; record how the receiver can reclaim and verify any state it still needs.
