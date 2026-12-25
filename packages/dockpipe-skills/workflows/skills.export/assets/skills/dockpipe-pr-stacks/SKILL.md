---
name: dockpipe-pr-stacks
description: Create, review, and repair dependent pull or merge requests with verified landing branches, numbered titles, and clear merge order. Use for stacks on GitHub, GitLab, Bitbucket, or Azure Repos and when deciding whether a separate review request is superseded.
metadata:
  short-description: Manage numbered PR and MR stacks
---

# Pull and merge request stacks

## External code reviews

Create every pull or merge request as a draft, including every layer of a stack.
Select draft mode at creation and verify the returned state. If the tool cannot
create drafts, stop before publishing and report the limitation.
Never mark a pull or merge request ready for review.

Require explicit current user authorization for each external review or re-review.
Leave reviewer selection to `dpi-pr-stacks`. If unavailable, follow an explicit
user choice or leave the review pending. Permission to publish or fix findings
does not authorize a review request.

Read existing checks and threads first. Address findings only within the user's
authorized scope and verify fixes locally.

## Verify the chain

Read the repository's publication guidance. Identify the hosting provider and edition, repository, intended landing branch, each open request's source and immediate target, exact head, and any recorded stack membership. Use provider readback and published Git refs; titles are for communication.

In a linear stack, the bottom request targets the landing branch and each upper request targets the source branch directly below it. Verify commit ancestry as well as branch names. Two requests with the same parent are siblings. Keep independent work separate and link dependencies that cross repositories. Before calling a sibling superseded, verify that its commits or full changes are present in the replacement and link its review evidence.

## Label and explain the landing order

Keep verification requests read-only. Create or extend provider stack membership only when authorized, and use the host's stack feature when it supports the verified chain. Otherwise describe it as a branch chain and link the adjacent requests. Number verified layers from the bottom, using titles such as `[2/4 → dev] Review the wire replay`. A title may also name the parent, for example `[2/4 on #18 → dev]` on GitHub or `[2/4 on !18 → dev]` on GitLab. Show a sibling's immediate target in its title and keep ordinal positions for the verified chain.

In the handoff, state the immediate target, final landing branch, and what merging a given request today actually lands. Include the native stack page when available. Recheck metadata, exact heads, current diffs, required checks, and unresolved review threads after an edit, a retarget, or a lower-layer merge. Refresh the numbering when the chain changes. Coordinate changes to shared layers with their owners. Leave approval, merge, queueing, and auto-merge to the user unless expressly authorized.

## GitHub

Read native membership from the pull request and [Stacks API](https://docs.github.com/en/rest/pulls/stacks). For a new stack of eligible PRs in one repository, pass the verified landing branch explicitly to `gh stack link --base <landing-branch> <bottom-pr-url> <top-pr-url>`; list every layer in order. To extend an existing stack, supply only the new upper PR numbers to `POST /repos/{owner}/{repo}/stacks/{stack_number}/add`. Read membership and order back before numbering titles. GitHub can land a contiguous native stack through the selected upper layer when its merge requirements pass. For a branch chain outside native stacks, use the verified immediate base to explain the merge result.

The optional `check-pr-stack-title.yml` caller runs on supported PR events and calls the reusable `github-pr-stack-title.yml` workflow. After changing stack membership, verify the current stack and its titles. After removing a PR, verify the remaining members directly or run the advisory manually using a remaining open member. Check the run for the notice confirming it checked open PR titles in the intended stack, then address any title warnings. If the notice is absent, verify titles directly or retry with a confirmed open member of the stack. A `stacked` event or title edit can start the advisory, which checks all open layers of a verified stack. GitHub skips `pull_request` workflows for PRs with merge conflicts and suppresses `edited` runs when a workflow uses its `GITHUB_TOKEN` to edit a title. If no advisory runs, verify the titles directly or run **Check PR stack title** from Actions with any open member’s PR number once the caller is on the default branch.

### Repair conflicts in an existing native stack

1. Confirm the stack number, ordered PRs, landing branch, and exact published tips. Before rewriting, identify the historical parent commit of each layer and record its commit range. A lower branch may have been rewritten since the upper branch was cut, so its current tip may not be the upper layer's original boundary.
2. With authorization to rewrite the affected heads, use a clean checkout and run `gh stack checkout <stack-number-or-pr-url>`, then `gh stack rebase`. Use a full PR URL when using a PR as the identifier. Resolve and stage conflicts in the worktree reported by the extension, then run `gh stack rebase --continue`. If the rebase is using the wrong layer boundaries, run `gh stack rebase --abort` and reconcile the history before trying again.

   If the extension explicitly reports it cannot determine a layer’s previous parent, confirm that neither the extension nor Git has a rebase in progress. In the isolated checkout, verify the historical parent and the intended current parent tip, then replay only the affected layer with `git rebase --onto <verified-current-parent> <verified-historical-parent> <affected-layer>`. For conflicts from this manual rebase, resolve and stage the files, then run `git rebase --continue`. Afterward, run `gh stack rebase --no-trunk` to cascade the repair through descendants without fetching or rebasing trunk.

3. Before pushing, verify that each rebased parent is an ancestor of the next layer. Compare each original layer's commit range and patch with its rebased range, accounting for deliberate conflict resolutions and any changes already present in the new base.
4. Confirm that the published tips still match the recorded snapshot, then run `gh stack push`. Keep the default atomic push and its per-branch `--force-with-lease` checks. If a lease fails, read back the stack and reassess the new changes before retrying. Preserve the existing PRs, targets, and membership. Recheck their heads, diffs, conflicts, and required checks on GitHub after the push.

See the [GitHub stacked PR CLI reference](https://docs.github.com/en/pull-requests/reference/stacked-prs-cli-commands).

## GitLab

Read the [merge request API](https://docs.gitlab.com/api/merge_requests/#get-single-merge-request) for the source and target projects and branches. Keep the `!number` MR links and the final branch in the handoff. When the installed CLI and repository workflow support the experimental [GitLab stacked-diffs workflow](https://docs.gitlab.com/user/project/merge_requests/stacked_diffs/), use it only within the authorized publication and history-rewrite scope. Inspect every target again after a lower MR merges. For ordinary chained MRs, verify and retarget the next MR if needed, then recheck its diff and pipeline. An MR's current target determines where it lands.

## Bitbucket

For Cloud, read the source and destination repositories and branches through the [Bitbucket pull request API](https://developer.atlassian.com/cloud/bitbucket/rest/api-group-pullrequests/). For Data Center, use its [pull request API](https://developer.atlassian.com/server/bitbucket/rest/v900/api-group-pull-requests/) and inspect `fromRef` and `toRef`. Describe an ordinary chain using the live destination of each PR. After a lower layer lands, check the next PR's destination, current diff, and merge checks before proceeding.

## Azure DevOps

On Azure Repos, use [the PR overview or `az repos pr show --id`](https://learn.microsoft.com/en-us/azure/devops/repos/git/view-pull-requests#open-a-pull-request) and inspect `sourceRefName` and `targetRefName`. Set an explicit target when opening each authorized layer, since Azure Repos can suggest one from branch history. After a lower layer lands, read back the next PR's target. When a retarget is needed and authorized, use [Change target branch](https://learn.microsoft.com/en-us/azure/devops/repos/git/pull-requests#change-the-target-branch-of-an-active-pull-request), then verify the preview merge and branch policies.
