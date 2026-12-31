# Code Mower Provider Matrix

Code Mower separates lane semantics from provider mechanics. The current
supervised-pilot line ships a small default path and makes every optional
provider's cost, privacy, and merge authority clear before it runs.

## Default Supervised-Pilot Profile

| Lane | Driver | Default role | Merge authority | Notes |
|---|---|---|---|---|
| Codex audit | `local_cli` | structured peer audit | eligible | Requires local Codex auth and GitHub label/comment access. |
| Claude audit | `local_cli` | structured peer audit | eligible | Normal Claude lane is `*-audit`; prose `*-review` is manual. |

The initial builder loop also defaults to Codex and Claude. Pass additional
session participants via `code-mower session start --with ...` (which records
participation without granting reviewer merge authority). Adding a calibrated
reviewer to `lanes:` in `.code-mower/policy.yml` is the separate explicit
policy decision that grants merge authority. Gitar remains available in
`saas_research` and the optional reviewer selections. See [sessions](sessions.md).

## Orchestrator Hosts

Orchestrator identity is separate from builder and reviewer selection. The
agent hosting a session is the default orchestrator.

| Host | Current qualification | Jira context posture |
|---|---|---|
| Codex | Qualified for session coordination, controller telemetry, and the local working-copy lease | Code Mower REST is authoritative; connected Atlassian Rovo MCP is optional read/context only |
| Claude Code | Qualified for the same session, telemetry, and lease contract | Code Mower REST is authoritative; connected Atlassian Rovo MCP is optional read/context only |
| Grok Build (formerly Cursor) | Qualified for the same session, telemetry, and lease contract (legacy `cursor*` identifiers remain permanently supported) | Code Mower REST is authoritative; Atlassian MCP is optional read/context only and noninteractive reads need approved tool access such as `--auto-review` |
| Antigravity | Owner-directed qualification for session coordination, guided context, controller telemetry, local working-copy lease, and headless `AntigravityRuntime` supervision (`antigravity-orchestrator-v1`) | Code Mower REST is authoritative; use the guarded Code Mower tracker commands for writes |
| Devin, Grok Bot, Muse, custom hosts | Recognized host identities for briefs and telemetry; execution remains an explicit handoff or provider-specific transport until separately qualified or explicitly admitted via `role_policy.<product>.<role>.owner_override` | No implicit Jira authority; use the guarded Code Mower tracker commands for writes |

The lease, shared Jira brief, and explicit Cursor qualification have been
available since `v1.4.0` and are present in
`code-mower==4.2.0`; see [Participants And Sessions](sessions.md) for
the operating contract.

## Provider Classes

| Class | Examples | Private repo support | Source exposure | Current posture |
|---|---|---|---|---|
| Local CLI | Codex, Claude Code, Antigravity CLI, Muse Code, Grok Build, Hermes CLI, Aider, CodeRabbit CLI | Yes, if local auth can read the repo | Usually sent to the provider behind the CLI unless provider is local-only | Codex/Claude default; Antigravity calibrated opt-in merge-authority (`antigravity-reviewer-v210`); others informational |
| API/local model | Qwen, Gemma, DeepSeek, Grok-compatible endpoints | Yes | Sent to configured endpoint; local endpoints can keep code local | Informational calibration |
| SaaS reviewer | Gitar, CodeRabbit hosted, Cursor BugBot, Greptile, Qodo | Yes, if GitHub App and plan allow | Provider sees PR diff/source context | Manual or informational until calibrated |
| Hosted async builder | Devin, Jules, Cursor Cloud Agents, Grok Bot-orchestrated runs | Yes, if app/API is authorized | Provider may clone or modify repo | Opt-in, paid, explicit trust boundary; record as `builder_run` metadata first |
| Protocol bridge | ACP-backed CLIs | Depends on underlying agent | Depends on underlying agent | Research only until runtime stabilizes |

## Provider Integration Guardrails

When Code Mower prompts or templates review provider-integration scaffolds, treat
sandbox/live boundaries as operational and billing risk. Commerce catalogs,
prices, entitlements, webhooks, and account objects should be read-before-create:
look up existing resources by stable external ids or lookup keys, use
idempotency keys where the provider supports them, and make the target
environment explicit before any write. Some providers expose sandbox/test
objects in a live parent-account namespace, so a "test" write is not proof that
the live catalog is untouched.

## Lane Details

| Lane id | Provider | Trigger | Cost policy | Private repo requirement | Current merge role |
|---|---|---|---|---|---|
| `codex` | Codex CLI | Code Mower label/wrapper | included/provider account | local checkout plus GitHub token | merge-gating eligible |
| `claude_audit` | Claude Code | Code Mower label/wrapper | included/provider account | local checkout plus GitHub token | merge-gating eligible |
| `claude_review` | Claude Code/manual | human request | none | local/user context | advisory only |
| `gitar` | Gitar | GitHub event/comment after opt-in label | included/provider plan | GitHub App enabled for repo | informational |
| `greptile` | Greptile | GitHub review/check | paid | GitHub App enabled for repo | informational |
| `qodo` | Qodo | manual opt-in comment/event | paid | GitHub App enabled for repo | informational |
| `cursor_bugbot` | Grok Build (formerly Cursor) BugBot | `bugbot run` or `@cursor review` | paid/Grok Build usage | GitHub App and BugBot repo enablement | informational (`xai` vendor family; permanent legacy `cursor_bugbot` id) |
| `devin` | Devin | Devin Sessions API v3 (`devin_api_v3`) | paid | service-user `DEVIN_API_KEY`, opaque `DEVIN_ORG_ID`, and exact `OWNER/REPO` in `CODE_MOWER_DEVIN_REPOSITORIES` | hosted compatibility lane; `devin_cloud` and `devin_api_v3` accepted campaign aliases; informational, not merge authority until independently calibrated; issue marker is optional audit evidence |
| `devin_cli` | Devin | local CLI transport / doctor contract | included/provider account | local checkout plus local auth | informational; not merge authority until calibrated; selectable for release campaigns through the maintained adapter; shares product `devin` with hosted transport, with distinct execution/provenance |
| `local_llm` | OpenAI-compatible endpoint | local runner | local or endpoint cost | endpoint receives selected code context | informational |
| `aider` | Aider CLI | local runner | local/provider account | local checkout plus model auth | informational |
| `gemini_cli` | Gemini CLI compatibility | local runner | provider account | local checkout plus API/auth | legacy informational |
| `antigravity_cli` | Antigravity CLI | local runner | provider account | local checkout plus local auth | calibrated opt-in merge-gating eligible (`antigravity-reviewer-v210`, 51-case benchmark verified) |
| `muse_cli` | Muse Code | local runner | provider account | local checkout plus local auth or Meta API key | informational |
| `grok_build` | Grok Build (formerly Cursor) | local runner | provider account | local checkout plus local auth or xAI API key | informational (`xai` vendor family; author-excluded from `cursor*`/`grok-build` PRs) |
| `hermes_cli` | Hermes Agent | local runner | provider account | local checkout plus local auth | informational |
| `coderabbit_cli` | CodeRabbit CLI | local runner | provider account | local checkout plus CLI auth | informational |
| `acp_bridge` | ACP-compatible agent | local runner | provider-dependent | depends on agent | research |

## Builder Providers

Builder providers are authoring surfaces, not review approvals. Record them
with `code-mower builder record` after they open a branch or pull request, then
run the normal reviewer lanes on the PR head. In the build-loop templates,
builder identity controls dispatch, single-writer branch ownership, and which
peer audit lanes must gate the PR.

| Builder id | Typical executor | Dispatch mechanism | Trust posture |
|---|---|---|---|
| `codex` | Codex CLI on the self-hosted Mac lane runner | `tier:R` plus `builder:codex`; legacy pre-v4.0 `lane-mac-runner.yml` opened `codex/...` PRs (on `v4.x`, builders open PRs directly with `CODE_MOWER_BUILDER:codex` while Cloud Gate + `code-mower worker` run reviewer lanes) | First-class local builder identity. The owning Codex branch is single-writer; Claude audit gates Codex-authored PRs. |
| `claude` | Claude Code CLI on the self-hosted Mac lane runner | `tier:R` plus `builder:claude`; legacy pre-v4.0 `lane-mac-runner.yml` opened `claude/...` PRs (on `v4.x`, builders open PRs directly with `CODE_MOWER_BUILDER:claude` while Cloud Gate + `code-mower worker` run reviewer lanes) | First-class local builder identity. The owning Claude branch is single-writer; Codex audit gates Claude-authored PRs. |
| `grok_bot` | Grok Build (formerly Cursor) Cloud Agents through a configured `@Build` or `@cursor` dispatch comment | `tier:R` plus `builder:cursor` (legacy `builder:grok-bot` also accepted); legacy pre-v4.0 `dispatch-lanes.yml` posted the configured mention (on `v4.x`, external/agent handoffs open PRs directly while Cloud Gate + `code-mower worker` run reviewer lanes) | Hosted builder identity for Grok Build (formerly Cursor). Legacy `builder:cursor`, `builder:grok-bot`, `cursor/`, and `cursor[bot]` remain permanently supported; runtime lineage resolution also recognizes `builder:grok-build`, `grok-build/`, `grok-build[bot]`, and `CODE_MOWER_BUILDER:grok-build` alongside them even on existing generated workflows. Shares the `xai` vendor family with `grok_build` and `cursor_bugbot`; Codex and Claude audits both gate before merge. |
| `cursor_cloud_agent` | Grok Build (formerly Cursor) Cloud Agents | Usually represented by `grok_bot` / `cursor` in Code Mower build-loop config; standalone provenance can still use `builder record` | Hosted async executor (`xai` vendor family). Legacy `cursor_cloud_agent` id remains permanently supported; treat source access, cost, and branch writes as explicit opt-in and never count it as reviewer approval. |
| `devin` | A Devin session dispatched externally (hosted) | External hosted dispatch or manual handoff, then `builder record` once a PR exists | First-class hosted builder identity; `devin_cloud` remains an accepted alias. Codex and Claude audits gate before merge. |
| `devin_cli` | Devin CLI on the self-hosted Mac lane runner (dispatch/lane id `devin`), or the local runner via the `code-mower` CLI wrapper | `tier:R` plus `builder:devin`; legacy pre-v4.0 `lane-mac-runner.yml` opened `devin/...` PRs (on `v4.x`, builders open PRs directly while Cloud Gate + `code-mower worker` run reviewer lanes), then `builder record` records `--provider devin_cli --executor devin_cli` | Local builder identity, separate from hosted Devin: dedicated disposable checkout plus the Devin CLI's own OS sandbox (`--sandbox --permission-mode auto` for local audits; source-edit tools are not approved), which is the actual security boundary — the checkout alone is not; the builder lane's separate write-capable posture uses `--permission-mode autonomous` and frozen shell-only-edit guidance; never `--export`/`--continue`/`--resume`, no session continuation or export. Shares the `builder:devin` label/branch-prefix dispatch identity with hosted Devin but is a distinct provenance identity and not merge authority until calibrated. |
| `antigravity` | Antigravity agent / `agy` CLI (agent handoff) | `builder:antigravity`, `antigravity/...` branches, or `CODE_MOWER_BUILDER:antigravity` trailer | Local or agent-handoff builder identity; author-excluded from its own PR reviews when `antigravity_cli` is active. Codex and Claude audits gate before merge. |

Example:

```bash
code-mower builder record \
  --provider grok_bot \
  --executor cursor_cloud_agent \
  --work-order .code-mower/work-orders/example.md \
  --pr OWNER/REPO#124
```

See [builders-grok-cursor.md](builders-grok-cursor.md) for the recommended
Grok Bot plus Cursor Cloud Agent flow.

## Google CLI Posture

Google announced that Gemini CLI stops serving individual free/Pro/Ultra
requests on June 18, 2026, while enterprise/API-key paths continue. Treat
`gemini_cli` as a legacy compatibility and historical-comparison lane. New
Google CLI calibration work should target `antigravity_cli` once the local
`agy` runtime, auth, prompt transport, and parser behavior are stable enough for
repeatable non-gating runs.

Reference:
<https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/>

## Benchmark Provenance Setup

Code Mower accepts operational dogfood without exact model names, but strong
provider comparisons need each reviewer event to identify the tool, version,
provider, model, and lens that produced it. Prefer the Code-Mower-specific
aliases when a vendor has multiple CLI surfaces, because those aliases prevent
one lane from accidentally inheriting another lane's model label.

| Provider lane | Preferred model env | Alternate model envs | Notes |
|---|---|---|---|
| Codex audit | `CODE_MOWER_CODEX_MODEL` | `CODEX_MODEL`, `OPENAI_MODEL` | Set to the model/profile you want benchmarked, for example `gpt-5`. |
| Claude audit | `CLAUDE_AUDIT_MODEL` | none | Mirrors the structured audit wrapper model. |
| Gemini CLI | `CODE_MOWER_GEMINI_MODEL` | `GEMINI_MODEL`, `GOOGLE_GENAI_MODEL` | Legacy compatibility lane; prefer Antigravity for new Google CLI work. |
| Antigravity CLI | `CODE_MOWER_ANTIGRAVITY_MODEL` | `ANTIGRAVITY_MODEL` | Deliberately does not inherit Gemini model env vars. |
| Muse CLI | `CODE_MOWER_MUSE_MODEL` | `MUSE_MODEL`, `META_MUSE_MODEL` | Use the Muse model id you want benchmarked. |
| Grok Build | `CODE_MOWER_GROK_MODEL` | `GROK_MODEL`, `XAI_MODEL` | Use the Grok Build or xAI model id you want benchmarked, for example `grok-4.6-build`. |
| Hermes CLI | `CODE_MOWER_HERMES_MODEL` | `HERMES_INFERENCE_MODEL`, `HERMES_MODEL` | Use the deployed inference model id. |
| Aider | `CODE_MOWER_AIDER_MODEL` | `AIDER_MODEL`, `AIDER_CHAT_MODEL` | Informational until calibrated. |
| CodeRabbit CLI | `CODE_MOWER_CODERABBIT_MODEL` | `CODERABBIT_MODEL` | Informational/manual lane. |
| ACP bridge | `CODE_MOWER_ACP_MODEL` | none | Research lane until runtimes stabilize. |
| Devin CLI | `CODE_MOWER_DEVIN_CLI_MODEL` | `DEVIN_CLI_MODEL`, `DEVIN_MODEL` | Informational local lane; not merge authority until calibrated. |
| Local LLM | `CODE_MOWER_LOCAL_LLM_MODEL` | `LOCAL_LLM_MODEL` | Use the local endpoint/model id you configured. |

These values are metadata, not secrets. Never store API keys, prompts, raw
diffs, transcripts, auth output, or secret-like values in model/version fields.
If model provenance is missing, `code-mower cloud doctor` reports the relevant
provider env names and CodeMower.com shows provider-specific provenance fixes.
You can generate the same setup plan from the installed package:

```bash
code-mower providers provenance-env
code-mower providers provenance-env --provider antigravity_cli --shell
```

## Muse CLI Policy

Muse Code is an experimental Meta local CLI lane. It is useful for calibration
as a builder/reviewer candidate, but it is not merge-gating by default.

Recommended setup:

- Install the CLI with Meta's installer and authenticate with `muse login`, or
  set `META_API_KEY`.
- If you prefer a local key file, set `META_API_KEY_FILE` to a file containing
  either a raw key or a shell-style `META_API_KEY=...` assignment.
- Set `CODE_MOWER_MUSE_MODEL` to the Muse model label you want benchmarked.
- For real audit runs that use local login state, set
  `MUSE_CLI_USE_AMBIENT_HOME=1` only in trusted local environments. Without an
  API key, Code Mower intentionally requires this opt-in before inheriting
  local Muse session state.
- Code Mower labels: `needs-muse-audit`, `muse-audit-done`,
  `muse-audit-blocked`.
- Code Mower command: `code-mower muse-cli --repo OWNER/REPO --pr NUMBER`.
- Real audits use Muse's `exec --json --prompt-file` transport with write,
  shell, and web tools disabled. Code Mower extracts the final response text
  and safe JSONL event metadata, but does not retain raw JSONL events because
  they can contain prompts and local paths.
- Muse audits default to `--max-model-steps 12`; lower values can fail before
  a final verdict on medium-sized PRs.

Keep Muse informational/manual until calibration shows it catches known
blockers, stays quiet on known-clean controls, and reports acceptable latency
and cost.

## Grok Build Policy

Grok Build is an optional local CLI lane. It is useful for peer-review and
calibration experiments, but it is not merge-gating by default.

Recommended setup:

- Install/authenticate the CLI with `grok login --device-code`, or set
  `XAI_API_KEY`.
- Set `CODE_MOWER_GROK_MODEL` to the model label you want benchmarked.
- For real audit runs that use local OAuth, set
  `GROK_BUILD_USE_AMBIENT_HOME=1` only in trusted local environments. Without
  an API key, Code Mower intentionally requires this opt-in before inheriting
  local Grok session state.
- Doctor accepts either an API key (`XAI_API_KEY`, `GROK_DEPLOYMENT_KEY`, or
  `GROK_API_KEY`) or `GROK_BUILD_USE_AMBIENT_HOME=1` for local OAuth. The
  ambient-home path is an explicit trust opt-in; API-key runs do not need it.
- Code Mower labels: `needs-grok-audit`, `grok-audit-done`,
  `grok-audit-blocked`.
- Code Mower command: `code-mower grok-build --repo OWNER/REPO --pr NUMBER`.
- Real audits use Grok Build's headless `--prompt-file` transport so large PR
  diffs do not have to pass through shell or argv limits.
- Real audits default to `--grok-max-turns 4`; use a lower value for cheap
  smoke runs or a higher value if Grok exits before returning structured
  verdict JSON.

Keep Grok Build informational/manual until calibration shows it catches known
blockers, stays quiet on known-clean controls, and reports acceptable latency
and cost.

## Cursor BugBot Policy

Cursor BugBot is useful to test as a convenience reviewer, but it should not be
merge-gating until repository-specific calibration supports promotion.

Recommended setup:

- Cursor dashboard trigger mode: Manual Only
- Review draft PRs: Off
- Autofix: Off
- Incremental review: Off during calibration
- Versioned repo guidance: `.cursor/BUGBOT.md`
- Code Mower lane: `cursor_bugbot`, informational, manual, paid

The observed disabled-repository response is:

```text
Skipping Bugbot: Bugbot is disabled for this repository.
```

That proves GitHub comments and Cursor's bot response path work, but it does
not prove the repo is enabled for BugBot reviews. Capture real enabled-output
examples before promoting the adapter beyond setup diagnostics.

## Private Repo Actions Cost Policy

Private GitHub repos can spend Actions minutes even on small metadata
workflows. The current default posture is:

- no recurring cron for optional hosted reviewers
- issue-comment labelers must have job-level trusted-author prefilters before
  checkout
- paid/manual lanes require an explicit lane label or manual trigger
- informational lanes must not be branch-protection requirements
- external apps may still spend provider credits or post comments according to
  their dashboards, but Code Mower should not spend Actions minutes parsing
  them unless the PR opted into that lane
- generated labelers trust configured lane bot authors; local audit runner
  comments should use the shared `DISPATCH_TOKEN` human-token secret because
  GitHub does not fire `issue_comment` labeler workflows for comments created
  by the built-in `GITHUB_TOKEN`

## Devin CLI Policy

`devin_cli` is the local Devin CLI informational lane. It is not merge authority
and is disabled by default.

- Setup: install `devin` and make it available on the self-hosted runner
  `PATH`. Verify readiness with a quiet probe that prints only a generic
  ready/not-ready result and never exposes account identity or auth details:
  `devin auth status >/dev/null 2>&1 && echo "devin auth ok" || echo "devin auth NOT ready"`. Optional: override the binary with
  `CODE_MOWER_DEVIN_CLI_COMMAND` and set `CODE_MOWER_DEVIN_CLI_MODEL` (or
  `DEVIN_CLI_MODEL`/`DEVIN_MODEL`) for provenance.
- Invocation: `code-mower devin-cli-audit --repo OWNER/REPO --pr NUMBER`, or
  (legacy pre-v4.0 copied workflow wrapper)
  `tools/run_devin_cli_audit_pr.sh --repo OWNER/REPO --pr NUMBER` from a
  support checkout.
- Calibration: keep `devin_cli` informational until it reliably catches known
  blockers, stays quiet on known-clean controls, and produces stable parseable
  output. Calibrate before any promotion to merge authority.
- Privacy: audits run with `devin --sandbox --permission-mode auto`
  (source-edit tools are not approved) and never pass `--export`, `--continue`,
  or `--resume`. The wrapper posts an authoritative `DEVIN_CLI_AUDIT_STATE`
  trailer and a metadata-only artifact with no raw transcripts, prompts, or
  secrets. See `docs/privacy-threat-model.md`.
- Workflow setup: `code-mower init` emits zero-workflow `.code-mower/policy.yml`
  only and does not copy `tools/run_devin_cli_audit_pr.sh` or modify
  `.github/workflows/local-cli-audit.yml` (both are legacy pre-v4.0 copied
  workflows, replaced by Cloud Gate + `code-mower worker`). Repositories opting
  into `devin_cli` invoke `code-mower devin-cli-audit` directly (or maintain a
  legacy pre-v4.0 `local-cli-audit.yml` matrix entry manually in a reviewed PR).

## Promotion Policy

The 20-sample builder evidence is summarized in the
[Provider Calibration Scorecard](provider-calibration-scorecard.md).
Builder delivery success does not change any lane's reviewer merge
authority.

A lane can move from informational to selective trigger or merge authority only
after calibration answers:

- Did it catch known blockers?
- Did it stay quiet on known-clean controls?
- Were findings actionable and accepted?
- How much did it cost?
- How long did it take?
- Did it leak or expose source beyond the repo's trust policy?
- Did it produce stable parseable output?

Default promotions:

- Codex audit: eligible for merge authority after local setup.
- Claude audit: eligible for merge authority after local setup.
- Claude doctor probe: use the provider-configured JSON sentinel probe with a
  cheap explicit model and budget cap (`--model sonnet`, `--max-budget-usd
  0.25`) instead of relying on the local Claude CLI's default model. Auth
  status fields are configured through `doctor_probe_auth_status_fields` so
  providers can use their own JSON field names without leaking raw output.
- Claude inherited-env failures: if `claude auth status` says logged in but
  real prompt probes return `401` inside a long-lived shell or app, run
  `code-mower claude-bounce`. It retries the real prompt with known stale
  Claude/Anthropic auth override variables removed and can write a sourceable
  unset snippet without deleting local Claude credentials.
- Gitar: informational until local corpus evidence justifies selective use.
- Cursor BugBot and other SaaS/manual lanes: informational until calibrated.
- Local/private model lanes: informational until false-positive rates are low.

## OSS Default Rule

Easy mode should never surprise users with provider spend or source exposure.
Every non-default lane must say:

- how it is triggered
- whether it is local or hosted
- whether it can see private code
- what secret or app access it needs
- whether it can affect merge readiness
- how to turn it off

See [Privacy And Threat Model](privacy-threat-model.md) for the data minimization and cloud export
rules that apply across providers.
