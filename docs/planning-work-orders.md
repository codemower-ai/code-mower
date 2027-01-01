# Planning And Work Orders

> **Note:** The legacy standalone `project-context`, `init project-context`,
> `plan`, and `work-order` CLI commands have been retired. Use checked-in repo
> Markdown docs, GitHub Issues, `code-mower context add`, `code-mower council`,
> and `code-mower session context *` instead.

Code Mower's reviewer lanes are useful only after a change exists. The planning
surface gives teams a lightweight way to turn product context, external docs,
and GitHub issues into implementation contracts before a builder starts.

The design is intentionally local-first:

- project doctrine lives in editable repo-local Markdown;
- external documents are recorded as metadata-only manifests by default;
- work orders are plain Markdown contracts;
- critique prompts are generated locally for whichever agents you want to ask;
- builder experiments can be seeded from the same work order without exposing
  source, raw diffs, raw transcripts, or private docs to CodeMower.com.

## 1. Establish Project Context

Create starter doctrine files in your repository directly (the legacy
`project-context` and `init project-context` CLI commands were retired).
Historically this layout used:

- `.code-mower/project-context/architecture.md`
- `.code-mower/project-context/hosting-environment.md`
- `.code-mower/project-context/ci-cd.md`
- `.code-mower/project-context/design-system.md`
- `.code-mower/project-context/quality-bar.md`
- `.code-mower/project-context/agent-team.md`
- `.code-mower/project-context/work-spec-template.md`
- `.code-mower/project-context/project-context-manifest.json`

Treat these as living repo doctrine. Put them in source control only when their
contents are safe for your repo. They are planning input, not cloud-bound data.

## 2. Add External Context

Record external docs without copying them into a cloud payload:

```bash
code-mower context add \
  --external ~/Downloads/product-requirements.md \
  --external ~/Downloads/testing-notes.md
```

This writes `.code-mower/context/external/external-context-manifest.json` with
path, byte size, checksum, and file metadata. Raw files stay where they are.

If you want a bounded local preview for text files, opt in explicitly:

```bash
code-mower context add \
  --external ~/Downloads/product-requirements.md \
  --include-preview
```

Previews are still local artifacts. Do not upload them unless you explicitly
intend to share their contents.

## 3. Create An Issue Plan

GitHub Issues are a better home than pull requests for architecture notes,
product requirements, and implementation specs. A PR should remain the coding
artifact.

Keep the plan directly on the GitHub issue timeline (the legacy `plan` CLI
subcommand was retired). The posted comment format used a hidden
`CODE_MOWER_PLAN_STATE` trailer so Code Mower can recover provenance later
without making the human-facing issue noisy. The local Markdown output carries
the same trailer, so local work orders can keep pointing back to the issue even
after the plan file moves between machines.

For private/offline drafting, write a local Markdown planning note with problem,
context, non-goals, acceptance criteria, and review protocol sections.

## 4. Draft A Work Order

The standalone `work-order` CLI command was retired. When a repository has a
configured context connection and policy (started with `code-mower session start
--work-item ...` and a `context:` config; see
[Context Delivery](context-delivery.md)), `code-mower session context prepare`
writes a session-scoped work order and a metadata-only `*.cloud-event.json`
sidecar containing repository, role lenses, review lanes, and Code Mower package
provenance (never issue bodies, source code, diffs, transcripts, or secrets).

Configure repository PR review lanes in `.code-mower/policy.yml` (`lanes`);
guided context sessions select participants via `code-mower session start --with ...`.
When implementation reaches a pull request, record PR delivery metadata with
`code-mower builder record` (the legacy `work-order attach-delivery` CLI
subcommand was retired). If a guided context session generated a
`*.cloud-event.json` sidecar, you can include it in
`code-mower cloud export --event work_order=PATH ...`.

## 5. Record Builder Provenance

After a hosted or manual builder opens a PR, record who authored the branch
without storing source, diffs, prompts, transcripts, or issue bodies:

```bash
code-mower builder record \
  --provider grok_bot \
  --executor cursor_cloud_agent \
  --issue owner/repo#123 \
  --pr owner/repo#124 \
  --branch cursor/billing-settings \
  --output .code-mower/builder-runs/billing-settings.cloud-event.json
```

Use `code-mower builder auto-record --pr-json "$GITHUB_EVENT_PATH"` from the
bundled builder-provenance workflow when the PR carries hosted-builder markers
such as Cursor agent links, `chatgpt-codex-connector`, `claude[bot]`, or
builder branch prefixes.

Then include the sidecar in the cloud bundle:

```bash
code-mower cloud export \
  --event builder_run=.code-mower/builder-runs/billing-settings.cloud-event.json \
  --output-dir .code-mower/cloud-benchmark-bundle \
  --repo-slug owner/repo
```

This records the authoring-side link `issue -> builder run -> PR` (reviewer
checks and merge outcomes are tracked separately via GitHub PR and reviewer-run
events).

## 6. Generate Critique Prompts

Ask multiple agents to improve the plan before implementation with
`code-mower council` (the legacy `work-order critique-plan` command was
retired).

## 7. Seed A Builder Experiment

When you want to measure authoring loops, author a builder-experiment spec JSON
directly (the legacy `work-order builder-experiment` CLI seeder was retired),
then plan or report with the existing builder-experiment surface:

```bash
code-mower builder-experiment plan \
  .code-mower/work-orders/billing-settings-builder-experiment.json \
  --json
```

## What This Does Not Do Yet

This is planning and measurement scaffolding, not a full autonomous builder
orchestrator. It does not:

- execute agent sessions, except for provider-specific tools that you run
  outside this planning surface;
- upload external docs;
- decide merge readiness;
- replace the normal Code Mower audit protocol.

That boundary keeps planning artifacts useful across provider adapters without
giving the planning command hidden execution or merge authority.

Trusted hosted Devin delivery is available through the packaged
[work-order library seam](devin-work-orders.md), with paid-create reconciliation,
private completion collection, and independent exact-head GitHub verification.
