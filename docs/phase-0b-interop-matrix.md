# Phase 0B Empirical Cross-Vendor Interop Matrix

- **Issue:** Part of [#1158](https://github.com/codemower-ai/code-mower/issues/1158) (Phase 0B Empirical Contract Spike)
- **Date:** 2026-12-08
- **Status:** Interim Empirical Baseline (sanitized public summary — zero private repository names, personal handles, local paths, hostnames, credentials, raw private diffs, or commercial billing details; `#1158` remains open until follow-up push / cost-attribution checks, hosted builder qualification, and `#1086` Linux container auth verification complete per [ADR-1096](adr-1096-operator-rescope.md) Section 3)
- **Controls & Consumers:** Records initial Phase 0B empirical probe evidence toward the exit gate in [ADR-1096](adr-1096-operator-rescope.md) and [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md), informing Wave 1A contract decisions for [#1088](https://github.com/codemower-ai/code-mower/issues/1088) (DB-free GitHub App gate evaluator), [#1152](https://github.com/codemower-ai/code-mower/issues/1152) (sanitized findings & read-first MCP), [#1114](https://github.com/codemower-ai/code-mower/issues/1114) (ACP integration), [#1093](https://github.com/codemower-ai/code-mower/issues/1093) (Devin integration), and [#1086](https://github.com/codemower-ai/code-mower/issues/1086) (Linux ACP container).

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
4. Complemented the GitHub App probes with local/runner CLI capability checks (`devin 3000.6.14`, `grok 1.0.107`, Claude Code CLI `2.1.x`) and prior GitHub Actions headless auth evidence (`CLAUDE_CODE_OAUTH_TOKEN`). Live target Linux container execution (`#1086`) was **not** run in this window because the local container daemon (`docker` / `colima`) was offline.

---

## 2. Executive Cross-Provider Empirical Matrix

### Universal Finding: Zero Passive Auto-Review On Brand-New Private Repositories

**None of the 5 vendor GitHub Apps auto-reviewed the newly created private throwaway interop sandbox repository on PR open**, even when installed with `All repositories` access — only GitHub Actions CI executed automatically. Every provider requires either an explicit on-PR `@mention`/command trigger or explicit per-repository dashboard/workflow opt-in. Code Mower's `v1.7` onboarding and `#1088` reconciliation loop must never assume passive zero-config reviews on new private repositories.

### Summary Across All 5 Contract Questions (`#1158`)

| Provider (Tier) | Current Phase 0B Status | Q1: Identity Signals (`login` / `app_slug` / trailers) | Q2: Model & Harness Provenance | Q3: Review / Check Surface & Exact-`HEAD` Binding | Q4: Fix-Loop Handoff | Q5: Auto-Review & Bot-PR Behavior |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **Devin** *(Tier 1)* | **Provisional** *(ACP CLI verified; live review, Bots attribution & builder pending)* | `devin-ai-integration[bot]`; CLI/ACP invocations accept explicit model/harness args; map bot login + commit author into all-commit-author exclusion | **Explicit CLI flag observed:** `devin acp --agent-type review --model <MODEL>` (`devin 3000.6.14`); live review output, cost/usage, and Devin Bots API v3 session/ACU attribution **Pending** | Native stdio ACP review interface (`read-only + shell`) confirmed on CLI; live end-to-end exact-`HEAD` review & follow-up push invalidation **Pending**; GitHub App silent without per-repo setup | `devin cloud drs` present on CLI; live fix-loop handoff **not exercised** (GitHub App requires per-repo Devin setup) | No passive auto-review and no reply to `@devin-ai-integration` / `@devin review` without per-repo Devin setup |
| **Grok Build CLI** *(Tier 1)* | **Provisional** *(CLI/models verified; live review & builder pending)* | Explicit CLI harness (`grok 1.0.107`) | **Explicit CLI catalog observed:** `grok models` enumerates `grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5`; live review cost/usage disposition **Pending** | Authenticated headless interfaces (`grok agent stdio`, `grok agent headless`) confirmed on CLI; live end-to-end exact-`HEAD` review & follow-up push re-review **Pending** | Headless CLI / ACP candidate; live fix-loop handoff **not exercised** | Local/container headless invocation avoids GitHub App opt-in friction; container runtime auth **Pending** |
| **Cursor Bugbot** *(Tier 1)* | **TRAIL** *(`v1.7.x` / `v1.8`)* | `cursor[bot]`, `app_slug: cursor` | Not observed (skipped due to repo opt-in gate) | Issue comment reply (`~2s` latency to `bugbot run`), no review produced without per-repo opt-in | Requires per-repo Bugbot dashboard opt-in first | No passive auto-review; `bugbot run` replied `"Skipping Bugbot: Bugbot is disabled for this repository."` despite `All repositories` App access |
| **Claude** *(Tier 1)* | **Verified (existing sealed CLI/runner)** / **Provisional (Claude Ship)** / **Pending (builder & container)** | `claude[bot]`; existing sealed self-hosted CLI runs via `local-audit-publication.yml` carry explicit lane/commit provenance | **Explicit on existing sealed CLI/runner (`claude -p`, CLI `2.1.x`):** structured JSON verdicts sealed with exact `head_sha`; Claude Ship payload provenance & cost/usage **Pending** | Existing sealed self-hosted runner lane publishes exact-`HEAD` verdicts; GitHub App reacted (`eyes`) to `@claude review` but required per-repo Cloud/workflow config to post a review (live Claude Ship exact-`HEAD` & follow-up push **Pending**) | Per [ADR-1096](adr-1096-operator-rescope.md) and public docs, Claude PR Steward declines approvals/status writes; live PR Steward fix-loop handoff **not exercised** | No passive auto-review without per-repo config; **PR Steward explicitly skips bot-opened PRs** and declines approvals/branch-protection edits; `CLAUDE_CODE_OAUTH_TOKEN` verified in Actions (target Linux container parity **Pending**) |
| **Codex** *(Tier 2)* | **Verified (existing sealed CLI + initial read-only `@codex review`)** / **Pending (follow-up push, cost, builder & container)** | `chatgpt-codex-connector[bot]`, `app_slug: chatgpt-codex-connector` | **Omitted on GitHub payloads:** neither `model_id` nor `harness_version` is present -> record explicit `"unknown"` (never guess; exclude from dedup key); cost/usage disposition **Pending** | Updatable issue comment (`<!-- codex-pull-request-review-summary -->` + `<!-- codex-review-state:v1 {...} -->` with 40-char `commit_sha`) + PR Review (`COMMENTED`, `<!-- codex-review-receipt:v1 -->`, 40-char `commit_id`) + inline comments (`<!-- codex-code-review-finding:v1 -->`, `![P2 Badge]`, `path`, `line`, `commit_id`); **follow-up push / clean-pass re-review invalidating prior `HEAD` is Pending** | Advertises `@codex address that feedback`, **but** replied `"To use Codex here, create an environment for this repo"` — cloud fix-loop requires per-repo Codex Cloud Environment (**builder not qualified**) | No passive auto-review on PR open; **`@codex review` worked immediately zero-config** (~65s turnaround); caught **1 of 2** seeded defects (P2 remainder cents; missed input validation) |
| **Capy** *(Tier 2)* | **TRAIL** *(`v1.7.x` / `v1.8`)* | Not observed on unconfigured sandbox repo; no local CLI installed | Not observed without per-repo onboarding and API spec | No response to `@capy review` on unconfigured private repo | Requires per-repo dashboard onboarding | No passive auto-review and no response to `@capy review` without per-repo onboarding |

---

## 3. Detailed Empirical Findings By Provider

### Tier 1 — Devin (`devin-ai-integration[bot]` / `devin 3000.6.14`)

- **GitHub App behavior:** Produced no passive auto-review on PR open and no automatic reply to `@devin-ai-integration` or `@devin review` on the unconfigured private throwaway interop sandbox repository. Per-repository Devin onboarding is required before GitHub App triggers become active.
- **Local / ACP CLI capability (`devin 3000.6.14`):** Empirically confirmed native **`devin acp --agent-type review --model <MODEL>`**, exposing a read-only + shell review agent over stdio Agent Client Protocol (ACP) with explicit `--model` selection, alongside **`devin cloud drs`** on the CLI surface.
- **Qualification boundary (Provisional):** CLI capability directly de-risks [#1114](https://github.com/codemower-ai/code-mower/issues/1114) (shared Python ACP v1 stdio client) and [#1093](https://github.com/codemower-ai/code-mower/issues/1093) (Devin lane integration), but **Devin remains Provisional (not yet qualified for merge authority or hosted building)** until live end-to-end exact-`HEAD` review execution, follow-up push re-review invalidation, cost/usage metadata disposition, Devin Bots API v3 per-PR session/ACU attribution, and a live fix-loop handoff are empirically recorded per [ADR-1096](adr-1096-operator-rescope.md) Section 3.

### Tier 1 — Grok Build (`grok 1.0.107`) & Cursor Bugbot (`cursor[bot]`, `app_slug: cursor`)

- **Cursor Bugbot GitHub App probe:** Produced no passive auto-review on PR open. When triggered explicitly with `bugbot run`, `cursor[bot]` (`app_slug: cursor`) replied within ~2 seconds:
  > `"Skipping Bugbot: Bugbot is disabled for this repository."`
  This empirically proves that per-repository dashboard opt-in is mandatory for Bugbot even when the GitHub App is installed on `All repositories`.
- **Grok Build CLI probe (`grok 1.0.107`):** Confirmed authenticated headless execution interfaces:
  - `grok agent stdio` (stdio transport suitable for ACP/structured harness integration)
  - `grok agent headless` (non-interactive batch execution)
  - `grok models` exposing explicit model identifiers: `grok-4.7`, `grok-4.7-build-fast`, `grok-4.6`, and `grok-4.5`
- **Qualification boundary (Provisional / Trail):** Grok Build CLI is a **Provisional** candidate for an explicit-provenance local/container or ACP lane pending live end-to-end exact-`HEAD` review execution, follow-up push re-review behavior, cost/usage metadata disposition, and target Linux container auth verification. Cursor Bugbot GitHub App integration trails to `v1.7.x` / `v1.8` behind per-repo dashboard opt-in.

### Tier 1 — Claude (`claude[bot]` / Claude Code CLI `2.1.x`)

- **GitHub App probe:** Produced no passive auto-review on PR open. Reacted immediately with an `eyes` emoji to `@claude review` on the unconfigured private throwaway interop sandbox repository (confirming event receipt), but did not post a completed review without per-repository Claude Code Cloud or workflow configuration.
- **Existing sealed self-hosted runner CLI (`claude -p`, CLI `2.1.x`):** Empirically verified headless non-interactive execution on self-hosted runners, emitting structured JSON audit verdicts sealed with exact `head_sha` through `local-audit-publication.yml`. `CLAUDE_CODE_OAUTH_TOKEN` headless auth was also previously verified in GitHub Actions (note: Actions auth does **not** prove target Linux container auth parity for `#1086`).
- **Policy, bot-PR, and approvals boundary:** Consistent with accepted [ADR-1096](adr-1096-operator-rescope.md) (`#1146`) and Anthropic's published Claude PR Steward behavior, PR Steward explicitly skips bot-opened PRs and declines PR approvals, branch-protection edits, status/check-run writes, and tag pushes. Combined with GitHub's `GITHUB_TOKEN` anti-recursion boundary (pushes performed with `GITHUB_TOKEN` do not trigger downstream Actions workflows), this confirms why Code Mower's neutral `#1088` gate evaluator belongs *above* vendor fix loops rather than inside one vendor's workflow.
- **Qualification boundary:** Existing sealed self-hosted CLI audit execution is empirically verified; **Claude Ship GitHub App review** remains **Provisional** (pending per-repo setup, exact-`HEAD` review binding, follow-up push invalidation, `.claude/approvals.yml` schema check, and cost/usage verification) and **Claude hosted builder / PR Steward fix-loop qualification remains Pending** (not exercised live).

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
- **Fix-loop handoff asymmetry (builder not qualified):** Although the Codex summary comment explicitly advertises `@codex address that feedback`, invoking that command on the unconfigured sandbox repository returned:
  > `"To use Codex here, create an environment for this repo"`
  Read-only `@codex review` therefore works zero-config, whereas cloud fix-loop writeback requires a configured per-repo Codex Cloud Environment and is **not qualified**.
- **Remaining Codex verification items (Pending):** (1) Follow-up push invalidating the earlier `HEAD` plus clean-pass re-review behavior on `<!-- codex-review-state:v1 -->` (required by ADR-1096 Section 3); (2) explicit cost/usage metadata disposition; (3) headless Linux container auth and billing posture for `#1086`.

### Tier 2 — Capy

- **GitHub App probe:** Produced no passive auto-review on PR open and no automatic reply to `@capy review` on the unconfigured private throwaway interop sandbox repository without per-repository dashboard onboarding.
- **CLI availability:** No local Capy CLI was installed or available for headless probing during Phase 0B.
- **Recommendation:** Defer Capy adapter implementation to `v1.7.x` / `v1.8` behind qualified `v1.7` lanes, contingent on per-repo onboarding and documented review/thread API schemas.

---

## 4. Contract Decisions And Qualification Boundaries For Wave 1A (`#1088`, `#1152`, `#1114`, `#1086`)

### 1. Lane Qualification Status (Reviewer Lanes vs. Hosted Builder Lanes)

- **Empirically Verified Today (Reviewer Lanes Only):**
  1. **Existing sealed self-hosted CLI audit lanes (`codex`, `claude -p` via `local-audit-publication.yml`):** Empirically verified exact-`HEAD` sealed verdict publication on self-hosted runners.
  2. **Codex GitHub review (`chatgpt-codex-connector[bot]` read-only `@codex review`):** Live exact-`HEAD` payload schema (`<!-- codex-review-state:v1 -->`, `<!-- codex-review-receipt:v1 -->`, `<!-- codex-code-review-finding:v1 -->`) and omitted provenance (`"unknown"`) empirically verified on a seeded-defect PR. **Follow-up push invalidation / clean-pass re-review and cost/usage metadata disposition remain Pending** before closing ADR-1096 Section 3 Track 1.
- **Provisional Reviewer Candidates (Pending Live End-To-End Verification):**
  - **Claude Ship GitHub App** — requires per-repo configuration and live verification of exact-`HEAD` binding, follow-up push re-review behavior, `.claude/approvals.yml` schema, and cost/usage metadata.
  - **Devin ACP review lane (`devin acp --agent-type review --model <MODEL>`)** — CLI surface confirmed, but live end-to-end exact-`HEAD` review execution, follow-up push re-review behavior, cost/usage metadata disposition, and **Devin Bots API v3 per-PR session / ACU attribution** remain **Pending**.
  - **Grok Build CLI (`grok agent stdio` / `grok agent headless`)** — CLI surface and explicit `grok models` IDs confirmed, but live end-to-end exact-`HEAD` review execution, follow-up push re-review behavior, and cost/usage metadata disposition remain **Pending**.
- **Hosted Builder Qualification — Explicitly Pending (No Hosted Builder Lane Qualified Yet):**
  - **No hosted builder lane is qualified yet.** Codex cloud writeback (`@codex address that feedback`) required an unconfigured per-repo Codex Cloud Environment; Claude PR Steward and Devin fix loops were not exercised on a live PR; Capy was deferred without per-repo onboarding.
  - Wave 1B Track 2's initial **hosted builder + independent reviewer pair qualification remains Pending** until a live bounded fix-loop handoff (consuming a blocking finding, pushing a fix commit to the same branch, and passing independent re-review on the new `head_sha`) is empirically recorded.
- **Trail to `v1.7.x` / `v1.8`:**
  - **Cursor Bugbot** (mandatory per-repo dashboard opt-in required before evaluation).
  - **Capy** (per-repo dashboard onboarding and API specification required; no local CLI available).

### 2. Exact-`HEAD` Binding, Provenance, And Dedup Contract (`#1088`, `#1152`)

- **Fail closed on SHA binding:** Every merge-eligible reviewer evidence source MUST carry a verifiable 40-character commit SHA (`commit_sha` / `commit_id` / sealed `head_sha`) equal to `pr.head.sha`. Unbound comments or stale-head reviews are informational only and never satisfy `code-mower/gate`.
- **Explicit `"unknown"` provenance (no fabrication):** When a GitHub App payload omits `model_id` or `harness_version` (empirically confirmed on `chatgpt-codex-connector[bot]`), record explicit `"unknown"` in `#1152` evidence payloads and telemetry — never guess or backfill from marketing defaults.
- **Dedup key stability:** Retain the Wave 1A review dedup key `(repo_id, pr_number, head_sha, reviewer_lane_id, review_spec_hash, policy_hash, context_hash)` with `model_id` and `harness_version` recorded as mandatory evidence fields **excluded from the dedup key** so omitted vs. explicit model identifiers do not fracture idempotency.
- **Cross-vendor + recall discipline:** Because a single frontier reviewer caught only 1 of 2 seeded defects on a small CI-green PR, single-vendor review remains insufficient as sole merge authority; `v1.7` enforces independent cross-vendor gating and `v1.8` calibration pairs FP/agreement with known-defect recall controls.

### 3. All-Commit-Author Exclusion & Bot-PR Guardrails (`#1088`)

To mechanically exclude any vendor that opens a PR or pushes fix commits to a branch from subsequently auditing that same branch — including agent-authored PRs pushed under a human Git identity without commit trailers — `#1088` MUST inspect all six **builder authorship signals** across the PR and its commit graph (preserving the established builder identity signals in [Code Mower Provider Matrix](provider-matrix.md)):

1. **PR creator identity:** `pull_request.user.login` (including bot logins such as `chatgpt-codex-connector[bot]`, `claude[bot]`, `devin-ai-integration[bot]`, `cursor[bot]`) and the PR-creating GitHub App identity when bot-opened.
2. **All commit authors & committers:** Every commit's GitHub `author.login`, `committer.login`, commit-creating GitHub App identity when present, and git author/committer identities across the PR branch.
3. **Builder labels (`builder:*`):** Repository PR labels established in [Code Mower Provider Matrix](provider-matrix.md) (such as `builder:codex`, `builder:claude`, `builder:cursor`, legacy `builder:grok-bot`, `builder:devin`, `builder:antigravity`).
4. **Builder-specific branch prefixes:** PR head branch prefixes (`head.ref`) established in [Code Mower Provider Matrix](provider-matrix.md) (such as `codex/...`, `claude/...`, `devin/...`, `antigravity/...`).
5. **Co-author trailers:** `Co-authored-by:` trailers in every commit message on the branch.
6. **Code Mower builder trailers:** `CODE_MOWER_BUILDER:` trailers in commit messages and PR metadata.

- **Reviewer identity vs. builder authorship separation:** GitHub App identities (`app.slug` and `[bot]` logins) on **PR reviews, review comments, and issue comments** MUST be used exclusively to attribute **reviewer evidence** to a reviewer lane — **never** as builder exclusion signals. Treating review or comment App identities as builder authorship would falsely exclude an independent reviewer merely because it published review findings on the PR (as demonstrated by `chatgpt-codex-connector[bot]` in the Phase 0B `@codex review` probe).

In parallel, `#1088`'s webhook + periodic polling reconciliation design eliminates reliance on `GITHUB_TOKEN`-triggered Actions chains and tolerates vendor-specific bot-PR rules (such as Claude PR Steward skipping bot-opened PRs or Codex Cloud fix-loops requiring per-repo environment setup).

### 4. Headless Linux Container Auth (`#1086`) — Pending (No Container Lanes Qualified)

- **Status: Pending — zero container lanes are currently qualified.**
- During the Phase 0B probe window, the local container runtime daemon (`docker` / `colima`) was offline on the probe host, so **no live container-image execution was verified for any provider**.
- Prior GitHub Actions headless auth verification (`CLAUDE_CODE_OAUTH_TOKEN`) does **not** prove target Linux container auth parity, and **Codex headless container auth and billing posture** (API key vs. subscription/OAuth without browser/keychain access) remains **untested**.
- Consistent with [ADR-1096](adr-1096-operator-rescope.md) Section 3 and [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md), `#1086` remains an **independent, non-blocking `v1.7` track** whose shipped container support is strictly restricted to providers empirically verified headless inside the target Linux container image (zero currently qualified), without delaying the cloud-only `#1088` pilot.

---

## 5. ADR-1096 Phase 0B Exit-Gate Reconciliation

| ADR-1096 Section 3 Spike Track | Empirical Verdict | Locked Wave 1A / 1B Disposition & Open Verification Items |
| :--- | :---: | :--- |
| **1. Cloud Reviewer Exact-`HEAD` SHA, Model/Cost & Devin Bots Attribution** | **Provisional (Pending Follow-Up Checks)** | **Empirical evidence recorded today:** existing sealed self-hosted CLI audit lanes (`codex`, `claude -p`) and initial read-only Codex GitHub review (`chatgpt-codex-connector[bot]` `@codex review`, `<!-- codex-review-state:v1 -->` + `commit_sha`/`commit_id`, explicit `"unknown"` model/harness). **Pending before exit-gate closure:** Codex follow-up push / clean-pass re-review invalidating an earlier `HEAD`, cost/usage metadata disposition, and live end-to-end verification of **Provisional** candidates (Claude Ship, Devin ACP + Devin Bots API v3 session/ACU attribution, Grok Build CLI). **No hosted builder lane is qualified yet** (Wave 1B Track 2 hosted builder + independent reviewer pair remains Pending). Cursor Bugbot trails to `v1.7.x` / `v1.8`. |
| **2. Capy Fit & Cross-Vendor Gate Trial** | **TRAIL** | Deferred to `v1.7.x` / `v1.8` behind qualified `v1.7` lanes; requires per-repo dashboard onboarding and API spec (no local CLI available). |
| **3. Linux Container Auth Parity & Codex Headless Auth (`#1086`)** | **Pending (No Container Lanes Qualified)** | Local container daemon was offline during Phase 0B; GitHub Actions `CLAUDE_CODE_OAUTH_TOKEN` verification does not prove target Linux container auth parity, and Codex headless container auth/billing posture remains untested. Per ADR-1096 Section 3, `#1086` container support stays restricted to empirically verified providers (zero currently qualified) while remaining non-blocking for the cloud-only `#1088` pilot. |
