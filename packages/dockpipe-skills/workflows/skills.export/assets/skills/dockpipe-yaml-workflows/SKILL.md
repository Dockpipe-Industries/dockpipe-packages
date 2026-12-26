---
name: dockpipe-yaml-workflows
description: Author and review Dockpipe workflow YAML, host and container steps, runtime and resolver selection, packaged calls, 1Password environments and remote delivery grants. Distinguish workflows from persistent environments.
metadata:
  short-description: Write and validate Dockpipe workflows
---

# Dockpipe YAML workflows

Read the project's configuration, lock and nearest working example. Match the CLI
and workflow schema to the selected release. Run `"$DOCKPIPE_BIN" --version` first.

## Choose the owner

A workflow describes one run. A strategy wraps its lifecycle. For a reusable VM or
container with independent state, use `environment generate` to author a definition,
then review it before authorized `environment apply`. A definition can reference a
provider workflow. A workflow step alone does not manage a persistent environment.

Keep product logic in package assets. Use `dockpipe-agentic-yaml` for DorkPipe
agent and model policy. For a new generic field, update validation, schema, editor
support, docs and tests together.

## Choose the step

```yaml
name: check
steps:
  - id: prepare
    kind: host
    cwd: artifacts
    cmd: echo ready
  - id: inspect
    runtime: dockerimage
    isolate: alpine:3.22
    cmd: uname -s
  - id: catalog
    package: dockpipe-skills
    workflow: skills.export
```

- Host commands run where Dockpipe runs, outside Docker policy. Omit step
  `runtime`, `resolver`, `isolate` and container security. Use `docker_preflight: false`
  only when no step or script needs Docker.
- Containers are the default. `cmd` runs inside, while `run` scripts run on the
  host beforehand. Set the substrate with `runtime`, the tool profile with
  `resolver` (e.g. `codex` when installed), and an image override with `isolate`.
  Prefer workflow defaults and override per container as needed. Declare resolver
  dependencies for logical `scripts/<resolver>/...` references.
- Set `package` to the child namespace and `workflow` to its name. Use its declared `inputs`. Omit
  `kind: host`, `cmd`, `act`, `resolver`, `isolate` and `security`. Never use
  `runtime: package`. Check availability with
  `"$DOCKPIPE_BIN" --package skills.export --workflow skills.export` for the compiled example.
- Prefer `cwd: artifacts` for producers. When checkout cwd is essential, use
  `cwd: repo` with `scopes: {source: repo, artifacts: artifacts}`. Relative
  `outputs` paths use the artifact root. Never export secrets through dotenv.

## Bind only required names

Install the secrets package and authenticate the 1Password CLI with Environment
support. In private `dockpipe.config.json`, set `secrets.environments.development`
to the following object. Map the workflow name to the provider variable.

```json
{
  "resolver": "onepassword",
  "parameters": {"environment_id": "your-environment-id"},
  "bindings": {"TOKEN": "SERVICE_TOKEN"}
}
```

For local use set `vault: environment` and select `--secret-environment development`.
Reject empty required values. Keep credentials out of logs, files and arguments.
Legacy `vault: op` templates are separate and cannot supply forwarding.

## Preview remote delivery

Check both versions for forwarding support. On compatible builds, use a paired
non-guest worker with delivery enabled. This entry workflow is remote-only.

```yaml
name: verify
vault: environment
forward_secrets: {environment: development, bindings: [TOKEN]}
docker_preflight: false
steps:
  - kind: host
    run: ./verify.sh
```

Put the reviewed executable beside the YAML. Alternatively omit `forward_secrets`
and pass `--secret-environment development --forward-binding TOKEN` to submit.
Never combine selections. Ordinary delivery forwards no bindings.

1. Preview with `"$DOCKPIPE_BIN" remote submit --node worker --id demo --workflow-file workflows/verify/config.yml --dry-run`.
   Review the directory snapshot, explicit `--include` inputs, `--dependency`
   closure and requested `--artifact` paths. Keep private configuration outside it.
2. Verify the paired fingerprint and preview with `--expected-fingerprint`.
   The worker owner must review the operation and digest before granting the
   preview's `binding_grant` via `remote worker --allow-binding-grant` for that process.
3. Recheck fingerprint and live generation, add `--expected-generation` and preview
   again. Only with operator authorization submit the same scope using
   `--approve-forward` with the fresh `sender_scope`. Pairing alone grants neither
   approval. Stop on drift. Never start workers or submit jobs to validate YAML.

## Check before execution

Run `"$DOCKPIPE_BIN" workflow validate path/to/config.yml` and check the matching
JSON Schema separately. For packaged workflows use `dockpipe-package-authoring`
to compile and test. Validation cannot prove installed dependencies or live grants.
