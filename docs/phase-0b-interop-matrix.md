# Phase 0B Empirical Cross-Vendor Interop Matrix

- **Issue:** [#1158](https://github.com/codemower-ai/code-mower/issues/1158) (Phase 0B Empirical Contract Spike)
- **Date:** 2026-12-08
- **Status:** Completed (sanitized public summary — zero private repository names, personal handles, local paths, hostnames, credentials, raw private diffs, or commercial billing details)
- **Controls & Consumers:** Satisfies the Phase 0B empirical exit gate in [ADR-1096](adr-1096-operator-rescope.md) and [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md), locking Wave 1A contract decisions for [#1088](https://github.com/codemower-ai/code-mower/issues/1088) (DB-free GitHub App gate evaluator), [#1152](https://github.com/codemower-ai/code-mower/issues/1152) (sanitized findings & read-first MCP), [#1114](https://github.com/codemower-ai/code-mower/issues/1114) (ACP integration), [#1093](https://github.com/codemower-ai/code-mower/issues/1093) (Devin integration), and [#1086](https://github.com/codemower-ai/code-mower/issues/1086) (Linux ACP container).

---

## 1. Probe Scope And Methodology

### Priority Tiers Evaluated

Following the locked Phase 0B priority order from [#1158](https://github.com/codemower-ai/code-mower/issues/1158):

- **Tier 1 (probed first):** Devin (`devin-ai-integration[bot]` / `devin 3000.6.14`), Grok Build (`grok 1.0.107`) & Cursor Bugbot (`cursor[bot]`, `app_slug: cursor`), and Claude (`claude[bot]` / Claude Code CLI `2.1.x`).
- **Tier 2:** Codex (`chatgpt-codex-connector[bot]`, `app_slug: chatgpt-codex-connector` / Codex CLI) and Capy.

### Live Blind Seeded-Defect PR Probe

All five vendor GitHub Apps were evaluated against **a private throwaway interop sandbox repository** with `All repositories` GitHub App installation access and **zero per-repository dashboard opt-in**:

1. Opened a pull request introducing a self-contained Python billing helper that **passed GitHub Actions CI**, while intentionally embedding **2 real defects**:
   - **Defect 1 (silent money loss):** Dropped remainder cents when splitting a total across seats.
   - **Defect 2 (missing input validation):** Accepted `seats <= 0` and `total_cents < 0` without raising a validation error.
2. Observed passive PR-open auto-review behavior across all five installed GitHub Apps.
3. Issued explicit on-PR trigger comments (`@codex review`, `@claude review`, `bugbot run`, `@devin-ai-integration` / `@devin review`, `@capy review`) and follow-up fix-loop handoff commands (`@codex address that feedback`).
4. Complemented the GitHub App probes with local/runner CLI capability checks (`devin 3000.6.14`, `grok 1.0.107`, Claude Code CLI `2.1.x`) and GitHub Actions headless auth verification (`CLAUDE_CODE_OAUTH_TOKEN`).

---

## 2. Executive Cross-Provider Empirical Matrix

### Universal Finding: Zero Passive Auto-Review On Brand-New Private Repositories

**None of the 5 vendor GitHub Apps auto-reviewed the newly created private throwaway interop sandbox repository on PR open**, even when installed with `All repositories` access — only GitHub Actions CI executed automatically. Every provider requires either an explicit on-PR `@mention`/command trigger or explicit per-repository dashboard/workflow opt-in. Code Mower's `v1.7` onboarding and `#1088` reconciliation loop must never assume passive zero-config reviews on new private repositories.

### Summary Across All 5 Contract Questions (`#1158`)

| Provider (Tier) | `v1.7` Status | Q1: Identity Signals (`login` / `app_slug` / trailers) | Q2: Model & Harness Provenance | Q3: Review / Check Surface & Exact-`HEAD` Binding | Q4: Fix-Loop Handoff | Q5: Auto-Review & Bot-PR Behavior |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **Devin** *(Tier 1)* | **GO** *(ACP review lane)* | `devin-ai-integration[bot]`; CLI/ACP invocations carry explicit harness/model metadata; map bot login + commit author into all-commit-author exclusion | **Explicit on ACP CLI:** `devin acp --agent-type review --model <MODEL>` (`devin 3000.6.14`) exposes explicit `--model` and CLI version | Native stdio ACP review agent (`read-only + shell`) binds directly to checked-out `HEAD`; GitHub App silent without per-repo setup | `devin cloud drs` available on CLI; GitHub App fix-loop requires per-repo Devin setup | No passive auto-review and no reply to `@devin-ai-integration` / `@devin review` without per-repo Devin setup |
| **Grok Build CLI** *(Tier 1)* | **GO** *(CLI / stdio lane)* | Explicit CLI harness (`grok 1.0.107`) | **Explicit:** `grok models` enumerates exact model IDs (`grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5`) | Authenticated headless interfaces (`grok agent stdio`, `grok agent headless`) bind directly to inspected `HEAD` | Headless CLI / ACP dispatch candidate on explicit branch | Local/container headless invocation avoids GitHub App opt-in friction |
| **Cursor Bugbot** *(Tier 1)* | **TRAIL** *(`v1.7.x` / `v1.8`)* | `cursor[bot]`, `app_slug: cursor` | Not observed (skipped due to repo opt-in gate) | Issue comment reply (`~2s` latency to `bugbot run`), no review produced without per-repo opt-in | Requires per-repo Bugbot dashboard opt-in first | No passive auto-review; `bugbot run` replied `"Skipping Bugbot: Bugbot is disabled for this repository."` despite `All repositories` App access |
| **Claude** *(Tier 1)* | **GO** *(sealed CLI/runner + per-repo Ship)* | `claude[bot]`; sealed CLI runs via `local-audit-publication.yml` carry explicit lane/commit provenance | **Explicit on CLI/runner (`claude -p`, CLI `2.1.x`):** structured JSON verdicts sealed with exact `head_sha` | Sealed runner/headless lane publishes exact-`HEAD` verdicts; GitHub App reacted (`eyes`) to `@claude review` but required per-repo Cloud/workflow config to post a review | Per [ADR-1096](adr-1096-operator-rescope.md) and public docs, Claude PR Steward runs its own fix loop on human PRs once configured, but declines approvals/status writes | No passive auto-review without per-repo config; **PR Steward explicitly skips bot-opened PRs** and declines approvals/branch-protection edits; `CLAUDE_CODE_OAUTH_TOKEN` verified headless in Actions |
| **Codex** *(Tier 2)* | **GO** *(GitHub connector + CLI sealed lane)* | `chatgpt-codex-connector[bot]`, `app_slug: chatgpt-codex-connector` | **Omitted on GitHub payloads:** neither `model_id` nor `harness_version` is present -> record explicit `"unknown"` (never guess; exclude from dedup key) | Updatable issue comment (`<!-- codex-pull-request-review-summary -->` + `<!-- codex-review-state:v1 {...} -->` with 40-char `commit_sha`) + PR Review (`COMMENTED`, `<!-- codex-review-receipt:v1 -->`, 40-char `commit_id`) + inline comments (`<!-- codex-code-review-finding:v1 -->`, `![P2 Badge]`, `path`, `line`, `commit_id`) | Advertises `@codex address that feedback`, **but** replied `"To use Codex here, create an environment for this repo"` — cloud fix-loop requires per-repo Codex Cloud Environment | No passive auto-review on PR open; **`@codex review` worked immediately zero-config** (~65s turnaround); caught **1 of 2** seeded defects (P2 remainder cents; missed input validation) |
| **Capy** *(Tier 2)* | **TRAIL** *(`v1.7.x` / `v1.8`)* | Not observed on unconfigured sandbox repo; no local CLI installed | Not observed without per-repo onboarding and API spec | No response to `@capy review` on unconfigured private repo | Requires per-repo dashboard onboarding | No passive auto-review and no response to `@capy review` without per-repo onboarding |

---

## 3. Detailed Empirical Findings By Provider

### Tier 1 — Devin (`devin-ai-integration[bot]` / `devin 3000.6.14`)

- **GitHub App behavior:** Produced no passive auto-review on PR open and no automatic reply to `@devin-ai-integration` or `@devin review` on the unconfigured private throwaway interop sandbox repository. Per-repository Devin onboarding is required before GitHub App triggers become active.
- **Local / ACP CLI capability (`devin 3000.6.14`):** Empirically confirmed native **`devin acp --agent-type review --model <MODEL>`**, which runs a read-only + shell review agent over stdio Agent Client Protocol (ACP) with explicit `--model` selection. Also confirmed **`devin cloud drs`** on the CLI surface.
- **Contract significance:** Directly de-risks [#1114](https://github.com/codemower-ai/code-mower/issues/1114) (shared Python ACP v1 stdio client) and [#1093](https://github.com/codemower-ai/code-mower/issues/1093) (Devin lane integration). Explicit `--model` selection yields deterministic `model_id` and `harness_version` provenance without payload scraping.

### Tier 1 — Grok Build (`grok 1.0.107`) & Cursor Bugbot (`cursor[bot]`, `app_slug: cursor`)

- **Cursor Bugbot GitHub App probe:** Produced no passive auto-review on PR open. When triggered explicitly with `bugbot run`, `cursor[bot]` (`app_slug: cursor`) replied within ~2 seconds:
  > `"Skipping Bugbot: Bugbot is disabled for this repository."`
  This empirically proves that per-repository dashboard opt-in is mandatory for Bugbot even when the GitHub App is installed on `All repositories`.
- **Grok Build CLI probe (`grok 1.0.107`):** Confirmed authenticated headless execution interfaces:
  - `grok agent stdio` (stdio transport suitable for ACP/structured harness integration)
  - `grok agent headless` (non-interactive batch execution)
  - `grok models` exposing explicit model identifiers: `grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, and `grok-4.5`
- **Contract significance:** Grok Build CLI is qualified as an explicit-provenance local/container or ACP lane in `v1.7` Wave 1B, while Cursor Bugbot GitHub App integration trails to `v1.7.x` / `v1.8` behind per-repo dashboard opt-in.

### Tier 1 — Claude (`claude[bot]` / Claude Code CLI `2.1.x`)

- **GitHub App probe:** Produced no passive auto-review on PR open. Reacted immediately with an `eyes` emoji to `@claude review` on the unconfigured private throwaway interop sandbox repository (confirming event receipt), but did not post a completed review without per-repository Claude Code Cloud or workflow configuration.
- **Local / Runner CLI (`claude -p`, CLI `2.1.x`):** Verified headless non-interactive execution on self-hosted runners alongside verified `CLAUDE_CODE_OAUTH_TOKEN` headless authentication parity in GitHub Actions, emitting structured JSON audit verdicts sealed through `local-audit-publication.yml`.
- **Policy, bot-PR, and approvals boundary:** Consistent with accepted [ADR-1096](adr-1096-operator-rescope.md) (`#1146`) and Anthropic's published Claude PR Steward behavior, PR Steward explicitly skips bot-opened PRs and declines PR approvals, branch-protection edits, status/check-run writes, and tag pushes. Combined with GitHub's `GITHUB_TOKEN` anti-recursion boundary (pushes performed with `GITHUB_TOKEN` do not trigger downstream Actions workflows), this confirms why Code Mower's neutral `#1088` gate evaluator belongs *above* vendor fix loops rather than inside one vendor's workflow.

### Tier 2 — Codex (`chatgpt-codex-connector[bot]`, `app_slug: chatgpt-codex-connector`)

- **Zero-config trigger & turnaround:** Produced no passive auto-review on PR open, but **`@codex review` worked immediately with zero per-repository dashboard configuration** (~65s end-to-end turnaround).
- **Exact review payload & exact-`HEAD` SHA binding:** Codex emits three coordinated GitHub surfaces — no Check Runs, and every surface carries a verifiable 40-character commit SHA:
  1. **Updatable summary issue comment** containing `<!-- codex-pull-request-review-summary -->` plus a structured JSON state block:
     ```html
     <!-- codex-review-state:v1 {"code_review":{"commit_sha":"<40-char>","has_any_findings":true,"has_unresolved_findings":true,"status":"completed"},"security_review":{...}} -->
     ```
  2. **PR Review (`state: COMMENTED`)** containing `<!-- codex-review-receipt:v1 -->` with an exact 40-character `commit_id`.
  3. **Inline finding review comments** containing `<!-- codex-code-review-finding:v1 -->`, severity badge (`![P2 Badge]`), `path`, `line`, and an exact 40-character `commit_id`.
- **Provenance gap:** Neither `model_id` nor `harness_version` appears in the GitHub payloads emitted by `chatgpt-codex-connector[bot]`. Wave 1A must therefore record explicit `"unknown"` whenever a provider omits those fields rather than guessing, and must exclude them from the idempotency dedup key.
- **Blind seeded-defect recall (1 of 2 caught):** On the CI-green Python billing helper PR, Codex caught **1 of 2** seeded defects — flagging the dropped remainder cents defect as **P2** — while **missing** the missing input validation defect (`seats <= 0` / `total_cents < 0`). This provides concrete empirical proof that single-vendor review misses real defects even in small, clean diffs, validating both independent cross-vendor review and known-defect recall controls in calibration.
- **Fix-loop handoff asymmetry:** Although the Codex summary comment explicitly advertises `@codex address that feedback`, invoking that command on the unconfigured sandbox repository returned:
  > `"To use Codex here, create an environment for this repo"`
  Read-only `@codex review` therefore works zero-config, whereas cloud fix-loop writeback requires a configured per-repo Codex Cloud Environment.

### Tier 2 — Capy

- **GitHub App probe:** Produced no passive auto-review on PR open and no automatic reply to `@capy review` on the unconfigured private throwaway interop sandbox repository without per-repository dashboard onboarding.
- **CLI availability:** No local Capy CLI was installed or available for headless probing during Phase 0B.
- **Recommendation:** Defer Capy adapter implementation to `v1.7.x` / `v1.8` behind the qualified `v1.7` Wave 1B lanes, contingent on per-repo onboarding and documented review/thread API schemas.

---

## 4. Contract Decisions Locked For Wave 1A (`#1088`, `#1152`, `#1114`, `#1086`)

### 1. Qualified `v1.7` Pilot Lanes (Go vs. Trail)

- **Go for `v1.7` Wave 1B:**
  1. **Codex:** GitHub connector parsing `<!-- codex-review-state:v1 -->` (and `<!-- codex-review-receipt:v1 -->` / `<!-- codex-code-review-finding:v1 -->`) with strict `commit_sha == pr.head.sha` binding, paired with the Codex CLI sealed lane.
  2. **Claude:** Sealed self-hosted runner / headless CLI lane (`claude -p`, `local-audit-publication.yml`, `CLAUDE_CODE_OAUTH_TOKEN`) plus Claude Ship GitHub App ingestion once per-repository setup is enabled.
  3. **Devin ACP & Grok Build CLI:** Devin ACP review lane (`devin acp --agent-type review --model <MODEL>`) and Grok Build CLI lane (`grok agent stdio` / `grok agent headless` with explicit model IDs from `grok models`).
- **Trail to `v1.7.x` / `v1.8`:**
  - **Cursor Bugbot** (mandatory per-repo dashboard opt-in required before evaluation).
  - **Capy** (per-repo dashboard onboarding and API specification required; no local CLI available).

### 2. Exact-`HEAD` Binding, Provenance, And Dedup Contract (`#1088`, `#1152`)

- **Fail closed on SHA binding:** Every merge-eligible reviewer evidence source MUST carry a verifiable 40-character commit SHA (`commit_sha` / `commit_id` / sealed `head_sha`) equal to `pr.head.sha`. Unbound comments or stale-head reviews are informational only and never satisfy `code-mower/gate`.
- **Explicit `"unknown"` provenance (no fabrication):** When a GitHub App payload omits `model_id` or `harness_version` (empirically confirmed on `chatgpt-codex-connector[bot]`), record explicit `"unknown"` in `#1152` evidence payloads and telemetry — never guess or backfill from marketing defaults.
- **Dedup key stability:** Retain the Wave 1A review dedup key `(repo_id, pr_number, head_sha, reviewer_lane_id, review_spec_hash, policy_hash, context_hash)` with `model_id` and `harness_version` recorded as mandatory evidence fields **excluded from the dedup key** so omitted vs. explicit model identifiers do not fracture idempotency.
- **Cross-vendor + recall discipline:** Because a single frontier reviewer caught only 1 of 2 seeded defects on a small CI-green PR, single-vendor review remains insufficient as sole merge authority; `v1.7` enforces independent cross-vendor gating and `v1.8` calibration pairs FP/agreement with known-defect recall controls.

### 3. All-Commit-Author Exclusion & Bot-PR Guardrails (`#1088`)

To mechanically exclude any vendor that opens a PR or pushes fix commits to a branch from subsequently auditing that same branch, `#1088` MUST inspect all five authorship signals across the PR and its commit graph:

1. **PR author:** `pull_request.user.login` (including bot logins such as `chatgpt-codex-connector[bot]`, `claude[bot]`, `devin-ai-integration[bot]`, `cursor[bot]`).
2. **All commit authors & committers:** Every commit's GitHub `author.login`, `committer.login`, and git author/committer identities across the PR branch.
3. **GitHub App identity:** `app.slug` on PRs, commits, reviews, and comments (for example `chatgpt-codex-connector`, `cursor`, `devin-ai-integration`, `claude`).
4. **Co-author trailers:** `Co-authored-by:` trailers in every commit message on the branch.
5. **Code Mower builder trailers:** `CODE_MOWER_BUILDER:` trailers in commit messages and PR metadata.

In parallel, `#1088`'s webhook + periodic polling reconciliation design eliminates reliance on `GITHUB_TOKEN`-triggered Actions chains and tolerates vendor-specific bot-PR rules (such as Claude PR Steward skipping bot-opened PRs or Codex Cloud fix-loops requiring per-repo environment setup).

### 4. Headless Linux Container Parity (`#1086`) — Independent Non-Blocking Track

- During the Phase 0B probe window, the local container runtime daemon (`docker` / `colima`) was offline on the probe host, so live container-image execution was not run in Phase 0B.
- `CLAUDE_CODE_OAUTH_TOKEN` headless authentication parity is already empirically verified in GitHub Actions, and both `devin acp --agent-type review --model <MODEL>` and `grok agent stdio` / `grok agent headless` provide explicit non-interactive stdio interfaces.
- Consistent with [ADR-1096](adr-1096-operator-rescope.md) and [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md), `#1086` remains an **independent, non-blocking `v1.7` track** whose shipped container lanes will include only providers verified headless inside the container image, without delaying the cloud-only `#1088` pilot.

---

## 5. ADR-1096 Phase 0B Exit-Gate Reconciliation

| ADR-1096 Section 3 Spike Track | Empirical Verdict | Locked Wave 1A / 1B Disposition |
| :--- | :---: | :--- |
| **1. Cloud Reviewer Exact-`HEAD` SHA & Provenance** | **SCOPED-GO** | Qualified Codex GitHub connector (`<!-- codex-review-state:v1 -->` + `commit_sha` / `commit_id`, explicit `"unknown"` model/harness provenance), Claude sealed runner/headless lane (+ per-repo Ship), Devin ACP review lane (`devin acp --agent-type review --model <MODEL>`), and Grok Build CLI (`grok agent stdio` with explicit `grok models` IDs). Cursor Bugbot trails due to mandatory per-repo dashboard opt-in. |
| **2. Capy Fit & Cross-Vendor Gate Trial** | **TRAIL** | Deferred to `v1.7.x` / `v1.8` behind qualified `v1.7` lanes; requires per-repo dashboard onboarding and API spec (no local CLI available). |
| **3. Linux Container Auth Parity (`#1086`)** | **SCOPED-GO (non-blocking)** | `CLAUDE_CODE_OAUTH_TOKEN` verified headless in Actions; local container daemon was offline during Phase 0B, so `#1086` executes as an independent non-blocking `v1.7` track gated on in-container auth verification per provider. |
