# CI runner resolver package

Use a provider resolver to identify and operate a CI runner on an enrolled
Dockpipe worker. The first resolver ships an inspection, archive verification,
and one-job session workflow for GitHub Actions. An enrolled guest can also run
an ordinary Dockpipe workflow directly, without enrolling a GitHub runner.

## Resolver contract

A resolver declares the `ci.runner` capability and provides a protocol identifier
and a package-relative session workflow in its profile. The
`dockpipe.ci.runner/v1` session model uses a caller-selected operation and the
actual worker OS and architecture. The initial resolver is
`dockpipe.github.actions-runner`; its session workflow is
`github-actions-runner-session`.

| Operation | Contract |
| --- | --- |
| Inspect | Read-only platform and capability admission. Emit provider asset metadata and the protocol version. Reject an unsupported worker before inspecting its archive, credentials, or execution state. |
| Verify | Verify the selected guest-local archive against the resolver's pinned size and SHA-256. Emit a verification receipt. |
| Run once | On an explicitly enabled guest, verify fresh staged bytes with the same lock, extract them in a disposable guest directory, and start one provider-specific job session. Return the listener exit status and unlink the disposable workspace when the session returns. |

The GitHub resolver uses a one-job JIT configuration issued by an independent
controller. A subsequent job needs a new configuration. Pause that controller
and let the current session exit when reclaiming the guest. The provider controller can report
runner health, issue a JIT configuration after checking the exact organization
runner group and trusted workflow, and revoke an offline, idle runner.
Guest provisioning, delivery of the secret to an enrolled guest, and
GitHub lifecycle operations still need live integration.

## Guest platforms

The lock pins [GitHub Actions runner v2.338.2](https://github.com/actions/runner/releases/tag/v2.338.2).
Linux, macOS, and Windows each have locked x64 and ARM64 assets. A locked asset
establishes resolution coverage. Running the workflow and taking a trusted job
on each target are separate acceptance steps. The test hook exercises platform
selection and the local archive and session contracts.

Use Python 3.10 or later on the worker. Extracting Unix runner archives also
requires a Python build with `tarfile.data_filter` support. The pinned upstream
runner retains its native platform and system library requirements.

## Local or enrolled-worker workflow

From the package checkout, use the absolute pinned Dockpipe executable. The
same workflow can be delivered through an approved Dockpipe worker profile.
Compile the package resolver with the pinned binary or install its reviewed
archive first. Inspect to obtain the release asset URL and digest for the guest:

```sh
DOCKPIPE_CI_WORKFLOW="$PWD/packages/ci-runner/resolvers/dockpipe.github.actions-runner/assets/workflows/runner-session/config.yml"
"$DOCKPIPE_BIN" --workflow-file "$DOCKPIPE_CI_WORKFLOW" \
  --resolver dockpipe.github.actions-runner
"$DOCKPIPE_BIN" --workflow-file "$DOCKPIPE_CI_WORKFLOW" \
  --var DOCKPIPE_CI_RUNNER_OPERATION=verify \
  --var DOCKPIPE_CI_RUNNER_ARCHIVE=/absolute/guest-local/runner.archive
```

The controller workflow is `github-actions-runner-controller`. On a Linux or
macOS controller, supply its administration credential as the
`DOCKPIPE_GITHUB_CONTROLLER_TOKEN` secret. Its operations use the following
inputs:

| Operation | Inputs |
| --- | --- |
| All | `DOCKPIPE_GITHUB_ORGANIZATION`, `DOCKPIPE_GITHUB_RUNNER_NAME` (a unique `dockpipe-` name) |
| `status` or `revoke` | `DOCKPIPE_GITHUB_RUNNER_ID` from the prepare receipt or a verified GitHub runner record |
| `prepare` | `DOCKPIPE_GITHUB_RUNNER_GROUP_ID`, `DOCKPIPE_GITHUB_TRUSTED_WORKFLOW` (for example `owner/repo/.github/workflows/pilot.yml@refs/heads/dev`), `DOCKPIPE_GITHUB_RUNNER_LABEL` (a `dockpipe-` label), and `DOCKPIPE_GITHUB_JIT_OUTPUT` (new file under an owner-only directory) |

Set `DOCKPIPE_CI_CONTROLLER_OPERATION` via the controller workflow. Use an
organization runner group dedicated to the selected repository and restricted
to the single trusted workflow at a protected branch ref. The controller
publishes the complete configuration as a new mode-0600 file and prints only
the runner receipt. Move the JIT configuration through the guest's secret
channel, then remove the controller copy.

If publishing fails after GitHub confirms the runner identity, the controller
attempts to revoke that exact registration. After an interrupted or unconfirmed
request, check the unique runner name in GitHub before retrying. To reclaim an
abandoned registration, stop the guest before invoking `revoke`. The controller
verifies the ID, name, offline status, and idle state before requesting removal.

For a trusted job, use the workflow operation `run-once` with
`DOCKPIPE_CI_RUNNER_ENABLE=true` and the same absolute archive location. Supply
`DOCKPIPE_GITHUB_JIT_CONFIG` through the guest's approved secret environment.
The guest validates the configuration file names and encoded contents before
starting the listener.
The controller's GitHub administration credential stays outside the guest.
Keep the guest isolated from host files, other LAN services, and Nucleon.

For the PipeLang pilot, dispatch the existing PipeLang workflow to the enrolled
macOS ARM64 guest first. Keep the GitHub pilot manually triggered and route its
job before queuing based on the operator's choice of runner. Choose the
GitHub-hosted ARM64 label whenever the M6 guest is disabled. Keep the production
workflow and native Intel coverage on their existing runners.
