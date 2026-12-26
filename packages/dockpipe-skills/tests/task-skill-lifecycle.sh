#!/usr/bin/env bash
set -euo pipefail

SKILLS="${1:?exported skills directory required}"
OBJECTIVE="$SKILLS/dockpipe-objective-execution/SKILL.md"
HANDOFF="$SKILLS/dockpipe-task-handoff/SKILL.md"
TOKEN="$SKILLS/dockpipe-token-optimization/SKILL.md"
STACKS="$SKILLS/dockpipe-pr-stacks/SKILL.md"

require_text() {
	local file="$1"
	local text="$2"
	local scenario="$3"
	if ! grep -Fq -- "$text" "$file"; then
		echo "missing lifecycle contract for scenario: $scenario" >&2
		exit 1
	fi
}

reject_text() {
	local file="$1"
	local text="$2"
	local scenario="$3"
	if grep -Fq -- "$text" "$file"; then
		echo "forbidden lifecycle contract for scenario: $scenario" >&2
		exit 1
	fi
}

require_text "$STACKS" 'Create every pull or merge request as a draft' "all layers start in draft"
require_text "$STACKS" 'Never mark a pull or merge request ready for review.' "agents never promote drafts"
require_text "$OBJECTIVE" 'superseded action is no longer authorized' "stored goals cannot restore authority"
require_text "$HANDOFF" 'Remove superseded actions from pending work' "handoff retires obsolete work"

# Check the actual paste-ready prompt as well as the surrounding author guidance.
python3 - "$STACKS" "$OBJECTIVE" "$HANDOFF" <<'PYTHON'
from pathlib import Path
import sys


def normalize(text):
    return " ".join(text.lower().split())


def require_ordered(text, *steps):
    remaining = normalize(text)
    for step in steps:
        _, found, remaining = remaining.partition(normalize(step))
        if not found:
            raise SystemExit(f"Missing or out-of-order handoff instruction: {step}")


stacks, objective, handoff = [Path(name).read_text() for name in sys.argv[1:]]
prompt = handoff.split("```text", 1)[1].split("```", 1)[0]
first_action = prompt.split("First action:", 1)[1].split("Hard stops:", 1)[0]

for name, instructions in [
    ("stack", stacks),
    ("objective", objective),
    ("handoff prompt", first_action),
]:
    policy = normalize(instructions)
    if "explicit current user authorization for each external review or re-review" not in policy:
        raise SystemExit(f"{name} must require current review permission")
    if "leave reviewer selection to `dpi-pr-stacks`" not in policy:
        raise SystemExit(f"{name} must delegate reviewer selection")

for path in sys.argv[1:]:
    guidance = normalize(Path(path).read_text())
    for conflict in (
        "coderabbit",
        "kodus",
        "leave external review initiation to the human",
        "leave review initiation to the human",
        "carry the exact objective, completion criteria, authority",
        "objective authority survives",
    ):
        if conflict in guidance:
            raise SystemExit(f"{path} restores conflicting policy: {conflict}")

require_ordered(
    prompt,
    "current_restrictions:",
    "Persistent goal:",
    "ownership evidence only",
    "Objective contract:",
    "current authority",
    "remaining done_when",
    "Pending boundary:",
)
require_ordered(
    first_action,
    "apply the latest user instructions",
    "before accepting ownership",
    "remove superseded actions from pending work, retries and completion criteria",
    "verify ownership",
    "execute only the current objective contract",
    "first authorized pending action",
)
require_ordered(
    handoff,
    "before transfer or activation",
    "create the transferred goal once using the current objective contract",
    "verify the current objective and limits",
)
PYTHON

require_text "$OBJECTIVE" 'checkpoint_policy: automatic_within_objective' "ordinary checkpoints stay in one objective"
require_text "$OBJECTIVE" 'handoff_policy: user_requested_only' "handoff requires the user"
require_text "$OBJECTIVE" 'continue without asking for approval or creating a fresh task' "objective advances without micro-approval"
require_text "$OBJECTIVE" 'Once the exact action is authorized, keep its' "authorized operations stay in the objective"
require_text "$OBJECTIVE" 'Do not invent approval seals, reuse policies, attempt budgets, or no-retry rules.' "no artificial authority limits"
require_text "$OBJECTIVE" 'No external effect' "zero-effect retry classification"
require_text "$OBJECTIVE" 'Idempotent or reconcilable effect' "idempotent retry classification"
require_text "$OBJECTIVE" 'Partial or unknown effect' "ambiguous effects require read-back"
require_text "$OBJECTIVE" 'A failed preflight that produced no external effect may be fixed and rerun.' "preflight is retryable"
require_text "$OBJECTIVE" 'tell the user briefly that the current' "context pressure is disclosed"
require_text "$OBJECTIVE" 'Keep working in' "context warning does not auto-handoff"
require_text "$OBJECTIVE" 'Use `dockpipe-task-handoff` only when the user requests a fresh task.' "handoff is user controlled"
require_text "$OBJECTIVE" 'run broad terminal verification once after the last material change' "broad proof is not repeated"
require_text "$OBJECTIVE" 'task-owned temporary log' "noisy output is bounded"

require_text "$HANDOFF" 'when the user explicitly requests it' "handoff entry is explicit"
require_text "$HANDOFF" 'mode: continue_objective' "single continuation mode"
require_text "$HANDOFF" 'transport_authority: user_requested' "transport authority is explicit"
require_text "$HANDOFF" 'A later' "future handoff needs another request"
require_text "$HANDOFF" 'A failed preflight or proven zero-effect attempt remains' "retry evidence survives transport"
require_text "$HANDOFF" 'Never create more than one task from' "one task per user request"
require_text "$HANDOFF" 'Target 500-900 words' "ordinary handoff is compact"
require_text "$HANDOFF" 'execute the pending boundary before expanding' "receiver starts from carried boundary"
require_text "$HANDOFF" 'Persistent goal:' "handoff envelope carries goal state"
require_text "$HANDOFF" 'Keep one active owner per objective' "single goal owner"
require_text "$HANDOFF" 'without a persistent goal' "ordinary handoffs stay available"
require_text "$HANDOFF" 'pause only the matching source goal when authorized' "source pause respects authority"
require_text "$HANDOFF" 'paused state before dispatch' "verify source retirement before dispatch"
require_text "$HANDOFF" 'Keep a matching active goal' "receiver does not duplicate a goal"
require_text "$HANDOFF" 'create the transferred goal once' "receiver establishes the carried goal"
require_text "$HANDOFF" "Read back the receiver's active goal" "verify receiver before execution"
require_text "$HANDOFF" 'reconcile the original request before any retry' "ambiguous creation is reconciled"
require_text "$HANDOFF" 'Do not poll the receiver' "no monitoring loop in the old task"

require_text "$TOKEN" 'Target 500-900 words' "ordinary continuation stays compact"
require_text "$TOKEN" 'temporary log and return only' "noisy output stays outside conversation context"

reject_text "$OBJECTIVE" 'waiting_for_gate' "objective has no gate state"
reject_text "$OBJECTIVE" 'single_entry' "objective cannot impose single-entry approval"
reject_text "$OBJECTIVE" 'Never retry' "objective cannot impose blanket no-retry"
reject_text "$OBJECTIVE" 'automatic_at_safe_boundary' "objective cannot auto-create tasks"
reject_text "$OBJECTIVE" 'enter_one_shot_gate' "objective cannot split gate execution"
reject_text "$HANDOFF" 'enter_one_shot_gate' "handoff has no gate-entry mode"
reject_text "$HANDOFF" 'resume_objective' "handoff has no gate-return mode"
reject_text "$HANDOFF" 'single_entry' "handoff cannot expire approval by policy"
reject_text "$HANDOFF" 'automatic_at_safe_boundary' "handoff cannot auto-create tasks"
reject_text "$HANDOFF" 'source_transport_limit' "handoff cannot manufacture transport budgets"
reject_text "$HANDOFF" 'receiver_context_handoff_limit_per_task' "handoff cannot manufacture receiver budgets"

require_text "$HANDOFF" 'reasoningEffort' "preserve source effort"
require_text "$HANDOFF" 'thinking: "medium"' "fallback when source effort is unknown"
require_text "$HANDOFF" 'fresh Claude chat' "Claude uses a manual handoff"

echo "persistent objective and user-requested handoff contracts OK"
