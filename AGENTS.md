# dockpipe-packages agent router

This public repository owns the extracted Dockpipe packages, their assets, tests,
examples and producer workflows. The generic runtime, CLI, desktop host and host
SDK belong to [Dockpipe](https://github.com/Dockpipe-Industries/dockpipe).
The compiler and language SDK belong to [PipeLang](https://github.com/Dockpipe-Industries/pipelang).
Routing: [docs/agents/index.yaml](docs/agents/index.yaml).

## Before editing

Read [ownership](docs/agents/ownership.md) and the selected package's README and
manifest. Preserve unrelated changes. Select an absolute pinned `DOCKPIPE_BIN`,
then read [validation](docs/agents/validation.md). Never copy runtime/compiler
source into this repository or use a sibling checkout as an implicit dependency.

## Rules

- Keep product behavior in the owning package's YAML, assets, scripts and tests.
- Use Dockpipe workflows as repository build, test and release entrypoints.
- Put workflow-specific scripts beside `config.yml`; shared helpers belong at
  the lowest common owning boundary. Do not add root script shadows.
- Preserve public manifests, package identities, state contracts, resource bounds,
  cancellation and expected-failure behavior during extraction.
- Typed `.pipe` models require the separately pinned PipeLang compiler/SDK. Native
  packages consume explicit pinned Dockpipe host SDK and other native SDK artifacts.
- Do not infer that source migration authorizes publication, credentials, provider
  operations, commits or pushes. Use the repository's runtime-owned Git contract.
- Secrets stay references; generated stores, resolved configuration, caches and
  test evidence do not become authored source.
- Report exact checks and skipped native/provider/platform proof. Portable test
  success is not native rendering or package-distribution qualification.

For dependent pull or merge requests, use [`dockpipe-pr-stacks`](packages/dockpipe-skills/workflows/skills.export/assets/skills/dockpipe-pr-stacks/SKILL.md) to verify the chain, number its layers, and show the final landing branch.

## Direction

The long-term ecosystem direction is a gradual C++ implementation across
Dockpipe, packages and PipeLang. Preserve behavior and public contracts through
bounded, independently verified replacements. This extraction does not implement
that rewrite. See [direction](docs/agents/cpp-direction.md).

## Type organization

Put each named record, class, struct, enum, or interface in its own file.
Name the file after the type using the language's file naming conventions.
Apply this rule to authored package code, tests, and fixtures, including PipeLang.

## Parameter wrapping and method documentation

- When a method or function declaration wraps, keep the first parameter on the
  declaration line. Put each remaining parameter on its own line, indented one
  level from the declaration. Follow language syntax and any required formatter.
- Use language-native documentation comments for public methods and functions,
  such as `///` XML comments in C#. Document private helpers the same way when
  callers need to know about a deadline, a side effect, or a failure condition.
  Describe the contract and meaningful parameters, results, cancellation, and
  failure behavior where they affect callers.

## Structured data and JSON

Apply this rule to authored code, tests, fixtures, and build tooling.

- Use typed request, response, and configuration models for structured data.
  Serialize and parse them through the language's standard library or the
  repository's existing codecs.
- In PipeLang, use `json(...) Record` and the generated codecs for stable
  schemas. Use `JsonNode` for genuinely dynamic payloads and the SDK JSON
  writer for dynamic structures.
- Use serializers or codecs to produce JSON. Compare decoded values in tests.
  Never assemble JSON through string concatenation, interpolation, or
  handwritten escaping outside intentional raw test fixtures.
- Tests may use or generate raw JSON when they deliberately exercise malformed
  input, exact wire bytes, protocol framing, or a size or streaming limit.
  Document the property or threshold under test and why the fixture needs
  control of the raw input.

## External Code Reviews

- Always create pull requests in draft mode.
- Never mark a pull request as ready for review.
- Never trigger CodeRabbit reviews or re-reviews.
- Address existing CodeRabbit findings when instructed.
- Only a human may authorize an external review.

## PipeLang ports and publication

When porting a workflow, compare its invariants with other consumers first.
Put reusable behavior in the owning PipeLang SDK library. Keep product formats,
release ordering and provider-specific arguments in the consumer's PipeLang
source. Limit host adapters to platform I/O, credential isolation and existing
wire encodings. Never keep a second policy implementation as a fallback.

Consume an explicit, versioned SDK artifact. Generate integrity data from the
build and verify it before use. Compare old and new plans, including headers,
signature sidecars, dry runs and failure paths. A failed payload receipt or
a change to any metadata file must block every metadata write. Test the
installed artifact outside the source checkout before retiring the old path.

## Readability review

Write authored code for the next maintainer. Preserve blank lines between
logical sections. Do not compress or remove spacing that aids readability.
Apply the same standard to tests, examples, scripts and authored templates.

- Give each statement its own line. Separate guard clauses, setup, domain
  decisions, side effects and result handling. Keep related statements together.
- Name values for their purpose and units. Give repeated dimensions, limits
  and protocol values a single meaningful name where the language permits.
- Keep the main path easy to scan. Extract cohesive operations at the owning
  layer when supported. Preserve error, cancellation and cleanup behavior.
- Read the final diff method by method. Check names, spacing, control flow and
  contracts. Never remove structure to save tokens. Edit the source of generated
  code and verify its output.
