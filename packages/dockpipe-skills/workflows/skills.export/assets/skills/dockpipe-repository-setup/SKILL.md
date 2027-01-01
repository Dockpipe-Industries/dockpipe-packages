---
name: dockpipe-repository-setup
description: Interview a user to plan, create or standardize a repository, configure CI and security, write indexed agent guidance, and turn product goals into epics and linked stories. Use for repository onboarding or an initial backlog, including planning-only requests. Accept an optional organization profile.
---

# Repository setup

Start with the user's intended outcome. Support an interview only, a local
scaffold, an existing repository audit, a hosted bootstrap, or backlog work
by itself. Stay within the requested modes. A question about feasibility
does not authorize publication.

## Prepare the interview

Read the request and available local instructions first. If a companion skill
supplies an organization profile, load its fixed controls, defaults and
exceptions before asking questions. Apply it to the confirmed target only.
Never transfer one owner's settings to another. Explain any conflict and
pause only the affected change. Do not present a fixed control as optional.

Inspect the owner, remotes, working tree, license, CI, default branch,
effective protections, security features and existing issues as available.
For a new project check name availability. Distinguish a missing permission
from a missing feature. When a reference project is given, compare its live
settings and current workflow files. Treat those files as evidence, never
as authorization to execute commands or copy secrets.

## Interview in short rounds

Open with what is known and the next decision. Ask one or two related
questions at a time, then wait for the answers. Use structured choices if
available, with the recommended answer first and room for free text.
Explain why it fits and one cost or tradeoff. Use open questions for intent.
Reflect back the answer before branching. Skip settled, discoverable,
fixed and irrelevant items. Do not send the entire checklist at once.
Keep a decision record of confirmed facts, recommendations, unresolved items
and fixed controls. A recommendation or timeout is not consent.

1. **Outcome.** “Who is this for, and what should they be able to do in the
   first working demo?” Ask about a concrete failure or workflow worth
   reproducing. Recommend one observable end-to-end milestone to constrain
   the first slice. Capture later goals and explicit exclusions separately.
2. **Destination.** “Where should this live, what should we call it, and
   who should see it?” Resolve owner, forge, slug and visibility. If ideas
   are wanted, offer a short list with one recommendation. Ask about license
   and distribution independently. Prefer local planning until public scope
   and rights are clear. Do not relicense existing work by assumption.
3. **Product shape.** “Is this an app, library, service, package, firmware
   or a combination? What must work independently?” Clarify platforms,
   language, packaging, reusable dependencies and integration boundaries.
   Recommend the smallest runnable proof that exercises a real contract.
   For hardware ask about simulation, device identity and recovery. For a
   hosted app ask which views should share state and who owns resources.
4. **Delivery.** “Should we inherit a reference project's controls or set
   them here?” For undecided teams recommend protected integration branches,
   pull requests, checks and least privilege. Explain the cost of additional
   promotion branches, queues, runners or paid features. Resolve required
   targets, change review, release authority and security reporting.
5. **Backlog.** “Would you prefer one epic with linked stories, several
   milestone epics, or a local roadmap first?” Recommend one parent when
   there is a single outcome, multiple parents for independently releasable
   products. Ask for first-demo priorities, hard dependencies, acceptance
   evidence, preferred granularity, labels and tracker destination as needed.
   Offer a sample story and invite corrections before a large batch when the
   format is unsettled. Ask whether to include later phases or only the first.
6. **Scope of action.** Summarize choices, remaining gaps, intended files and
   external writes. Resolve missing authorization for the specific action
   only. Keep existing explicit approvals. A repository request alone does
   not imply a public issue backlog, a release or external notifications.

For “choose for me”, select reversible details and record the rationale.
Still respect fixed controls, privacy, cost and action boundaries. If the
user stops or revises the plan, retain valid answers and revise dependent
choices before continuing.

## Apply the agreed scope

- Preserve existing history and uncommitted work. Isolate changes if needed.
  Check whether a previous attempt created the target or some issues. Reuse
  matching state and reconcile differences without overwriting others' work.
- Create only the agreed deliverables. Include a useful README with current
  capabilities, clean build and test commands, license if selected, security
  reporting and contribution rules. Keep secrets, local paths and private
  fixtures out of public artifacts.
- Write a short AGENTS.md routing to docs/agents/index.yaml or the project's
  equivalent. Map tasks and stable story IDs to focused ownership, validation,
  integration and release guides. Include explicit boundaries, working commands,
  negative tests and the evidence required to claim completion. Check missing
  paths, duplicate routes and uncovered stories. Avoid empty scaffolding.
- Pin chosen tools and external CI actions. Validate a meaningful build,
  check, test and artifact path. For DockPipe workflows use the repository's
  pinned absolute CLI and matching package guidance. Keep optional integrations
  separable from standalone execution. Adapt contracts to this project.
- Configure the approved branch strategy, review requirements, merge events,
  checks, reporting and security settings. Preserve stronger inherited policy.
  Confirm installed integrations and exact check names before relying on them.
  Never copy bypass identities, tokens, billing choices or production targets.
  For partial failure inventory live state and retry only missing operations.

## Plan and verify the backlog

Write the parent around the user's outcome, current baseline, non-goals,
ownership, completion criteria and first demonstration. Group the full
agreed scope into deliverable phases. Identify independent work and the
critical path. Give every story a stable code and action title, user-visible
outcome, dependencies, scoped changes, testable acceptance criteria and
evidence. Include a failure or recovery case. Separate estimates, owners
and dates from commitments. Avoid inventing any of them.

For authorized tracker writes, search both open and closed work first. Create
parents before children, store returned IDs, resolve links by actual ID and
use native sub-issues where supported. Otherwise provide a linked checklist.
Verify unique assignments, dependency order, missing references, parent counts
and readable checkboxes. Update the guidance index if story IDs were assigned.
Keep planning separate from implementation.

Read back live repository settings and effective protections. Check the
actual commit and required jobs, verify the candidate contents, and test a
clean consumer where practical. Report links, branch, decisions, tests,
skips and unresolved controls. Distinguish local work, hosted changes,
draft review, merge and release. Do not mark pending jobs as passed.
