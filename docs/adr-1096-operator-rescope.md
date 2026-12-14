# ADR-1096: Re-Scope `#1096` v1.7 Operator To A DB-Free Merge Bar, Thin MCP Server, And Single Linux ACP Container

- **Status:** Accepted (2026-12-07, Owner Checkpoint 0 approved via [PR #1146](https://github.com/codemower-ai/code-mower/pull/1146))
- **Date:** 2026-12-07
- **Primary epics:** [#1096](https://github.com/codemower-ai/code-mower/issues/1096) (`v1.7.0` Operator), [#1114](https://github.com/codemower-ai/code-mower/issues/1114) (`v1.7` ACP transport)
- **Normative contract retained:** [Operator contract v1](operator-contract-v1.md) ([#1085](https://github.com/codemower-ai/code-mower/issues/1085) / [PR #1101](https://github.com/codemower-ai/code-mower/pull/1101))
- **Strategic context:** [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md)

## 1. Context

Epic [#1096](https://github.com/codemower-ai/code-mower/issues/1096) originally planned `v1.7.0` as one coupled single-tenant always-on Operator combining a Linux container (`#1086`), durable persistence with compare-and-swap leases (`#1087`), GitHub App service credentials and event reconciliation (`#1088`), a private remote Board (`#1089`), observe-only shadow execution (`#1090`), and bounded active dispatch (`#1091`).

Two sets of evidence since `#1096` was opened require re-scoping delivery order without discarding the frozen contract:

1. **GitHub Actions label-bus fragility is an immediate operational bottleneck.** Dogfooding on `v1.6.x` exposed repo-wide concurrency cancellation ([#1130](https://github.com/codemower-ai/code-mower/issues/1130)), truncated label pagination ([#1131](https://github.com/codemower-ai/code-mower/issues/1131)), terminal-label requeue gaps ([#1132](https://github.com/codemower-ai/code-mower/issues/1132)), missed decision-comment recomputations ([#1133](https://github.com/codemower-ai/code-mower/issues/1133)), unmapped failed audit runs ([#1134](https://github.com/codemower-ai/code-mower/issues/1134)), and GitHub's 2026-12-02 default `pull_request_target` block on public repositories. Waiting for full durable-daemon infrastructure (`#1087`–`#1091`) before replacing the workflow label bus delays laptop-off reliability by months.
2. **Execution compute is commoditizing while merge governance is appreciating.** As synthesized across six multi-model strategy reviews in [Code Mower v2 Strategy Synthesis And Roadmap](v2-strategy-synthesis.md), vendor clouds and persistent manager-worker orchestrators—with **Devin Bots** now joining Capy Captains, Factory Missions, and Antigravity `/swarm` + Remote Agents as the fourth heavily funded persistent manager-worker cloud orchestrator alongside Claude Code Cloud, Codex Cloud, and Cursor Cloud—increasingly own laptop-off execution. This further validates splitting `#1096`: Code Mower's durable value is vendor-neutral, exact-`HEAD`, calibrated merge governance rather than building a bespoke multi-provider daemon or compute farm before real pilot volume justifies persistent state.

## 2. Decision

### 2.1 Retain `docs/operator-contract-v1.md` (`#1101`) As The Normative Schema Contract

[Operator contract v1](operator-contract-v1.md) (merged in [PR #1101](https://github.com/codemower-ai/code-mower/pull/1101), closing [#1085](https://github.com/codemower-ai/code-mower/issues/1085)) remains the authoritative, closed schema and semantic contract for Operator policy, qualification, work lifecycle, lease fencing, durable intents, recovery, and metadata-only projections (`operator_policy_v1.schema.json`, `operator_state_v1.schema.json`, `operator_contract_v1.fixtures.json`, and `operator_contract_v1.py`).

- Re-scoping `#1096` **sequences** implementation; it does **not** weaken or silently bypass `#1101` invariants.
- Every `v1.7` service, adapter, and projection MUST preserve explicit repository allowlists, exact-`HEAD` binding, author-excluded independent review, metadata-only projection boundaries, and human-owned merge-authority rules (specifically, the `v1` Operator pilot always requires a human to approve and perform every merge).
- **Explicit Wave 1A versioned exception precondition for DB-free `post_bounded_status`:** Because `operator_policy_v1.schema.json` classifies `post_bounded_status` in `authority.mutations` and [Operator contract v1](operator-contract-v1.md) requires an atomically persisted `code_mower.operatorActionIntent.v1` record and lease fence before any remote mutation, **Wave 1A MUST freeze an explicit, versioned contract addendum before `#1088` implementation begins**. That addendum defines a narrow DB-free exception scoped **solely** to idempotent `code-mower/gate` commit-status publication (`post_bounded_status`) keyed on `(repo, pr_number, head_sha)`—where GitHub's exact-`HEAD` status endpoint converges idempotently across webhook redeliveries and periodic polling sweeps (skipping writes when the current `code-mower/gate` status for `head_sha` already matches the computed verdict)—while keeping every other `#1101` invariant intact. As of `v1.14` (`#1288`), this same narrow idempotent `post_bounded_status` exception also permits the opt-in shadow cutover context `code-mower/gate-shadow` (restricted strictly to `{"code-mower/gate", "code-mower/gate-shadow"}` at the client policy boundary) so per-repo shadow validation never collides with GitHub Actions' `code-mower/gate`. No other `authority.mutations` entry may be exempted from `#1087` persistence.
- Any autonomous Operator-initiated remote mutation (such as autonomous dispatch or multi-round fix loops under `#1091`) remains governed without exception by `#1101`'s mandatory durable action intents, compare-and-swap lease fencing, and cumulative budget reservation (`#1087`), and is therefore deferred to `v1.8` rather than run DB-free in `v1.7`.
- Schema validation remains necessary but insufficient for authority: every mutation path still requires authenticated owner policy, live state verification, and explicit adapter authorization.

### 2.2 Split `#1096`: Ship `#1088`, Thin MCP Server, And Single Linux ACP Container First In `v1.7`

`#1096` is split so laptop-off merge gating and provider-neutral integration ship first in `v1.7` without requiring a database:

1. **Priority 1 — DB-free resident GitHub App merge bar ([#1088](https://github.com/codemower-ai/code-mower/issues/1088)):**
   - Deploy as a lightweight off-laptop resident GitHub App service driven by GitHub webhooks **plus a mandatory periodic polling reconciliation sweep from day one** (because GitHub does not automatically redeliver failed or missed webhooks).
   - Support a deterministic `--once` single-pass reconciliation mode alongside the resident webhook + polling loop for local verification, manual catch-up, and CI testing.
   - **Minimal GitHub App permissions (never `contents: read` or `contents: write`):** request only `statuses: write`, `pull_requests: read`, `issues: read`, and `checks: read`. Omitting `contents` prevents repository tree/blob reads, clones, archive downloads, and any push or merge mutations. Because GitHub's `pull_requests: read` permission still allows reading PR file `patch` hunks (for example via `GET /repos/{owner}/{repo}/pulls/{n}/files`), the `#1088` service MUST enforce the metadata-only boundary in code: request only structured metadata (never diff/patch media types), strip and discard any `patch` field immediately at the HTTP client boundary, never persist, project, or log diff text, and verify that invariant with automated tests.
   - **Backward-compatible `code-mower/gate` commit status (publish-only, human-merged `v1` pilot, gated by Wave 1A addendum):** after Wave 1A freezes the explicit versioned `post_bounded_status` DB-free exception above, continue publishing the existing `code-mower/gate` commit status in `v1.7` idempotently (skipping redundant writes when `head_sha` already carries the matching status) so promoted repositories keep existing branch-protection rules without a breaking migration. Consistent with [Operator contract v1](operator-contract-v1.md), the `#1088` App **never merges pull requests** (it holds no `contents: write` permission), and **unattended merging is explicitly excluded from the `v1.7` Operator pilot**: a human always approves and performs every `v1.7` pilot merge unless a future versioned revision of [Operator contract v1](operator-contract-v1.md) authorizes unattended merging. (Repositories outside the `v1.7` Operator pilot that separately enable `v1.6.1`'s opt-in `code-mower:auto-merge` workflow retain live label re-verification inside that separate repository workflow, never inside `#1088`.)
   - **Workflow collapse:** reduce repository workflow footprint to 0–2 workflows for cloud-only adopters, while owner-compute audit repositories retain the verified local-audit publication chain.
   - **Deterministic pre-review and gate invariants:** enforce green CI before paid review spend, exact-`HEAD` SHA binding (`commit_id == pr.head.sha`), author-excluded cross-vendor review, scope/protected-path guards (using changed file paths and metadata only, never persisting diff bodies), and test-integrity checks (rejecting silently deleted or skipped tests based on structured check/path signals). `#1088` acts strictly as an idempotent status evaluator and never performs autonomous provider dispatch.
2. **Co-priority — Thin MCP server ("ACP in, MCP out"):**
   - Expose Code Mower's existing JSON command surface (lane status, gate state, work-order helpers, decisions, calibration reports, and doctor diagnostics) through a thin Model Context Protocol server so host agents (Antigravity, Claude Code, Codex, Devin, Cursor, Capy) call structured tools rather than parsing CLI stdout.
3. **Co-priority — Single Linux ACP container ([#1086](https://github.com/codemower-ai/code-mower/issues/1086), [#1115](https://github.com/codemower-ai/code-mower/issues/1115)–[#1116](https://github.com/codemower-ai/code-mower/issues/1116)):**
   - Package one reproducible non-root Linux container image (`#1086`, including `doctor --container` diagnostics) paired with the shared Python ACP v1 stdio client (`#1115`) and validated Code Mower result / sanitized Board telemetry layer (`#1116`).
   - Preserves a dual-track billing posture: zero-infra metered cloud lanes are the onboarding default, while the single Linux ACP container supports BYO-CLI / subscription lanes **strictly scoped to providers verified headless in the Phase 0B auth check**.
   - Demotes the macOS LaunchAgent runner in maintained guidance to a cost-optimized local fallback rather than a required control plane.
4. **Owner-initiated cloud builders and reviewers (`#1092`–`#1094` + cloud lanes):**
   - Integrate first-class **owner- or host-agent-initiated** single-shot dispatch (invoked explicitly via CLI, MCP tool, or existing authorized Slack command under the existing `v1.6` local/session lease and work-order boundary—never autonomous background Operator dispatch) and exact-`HEAD` review ingestion for **Devin Bots** & Devin API v3 (`#1093`–`#1094`), Codex Cloud / Agents API, Claude Code Cloud / Action, Antigravity Remote/Swarm, and Capy (if Phase 0B passes).
   - Extend `#1093` to trigger a **Devin Bot** via webhook/API v3 with compact issue and contract references under the 200 KB payload cap so the Bot runs its internal build + browser-QA loop as a black-box builder.
   - Enforce strict author-exclusion at the merge bar across every builder/reviewer pair: for example, `builder:devin` Bot PRs cannot clear `code-mower/gate` on Devin Review alone and require independent exact-`HEAD` PASS verdicts from another vendor (just as Capy-authored PRs cannot clear merge authority on Capy Review alone).

### 2.3 Defer Check Run Migration And Durable Persistence (`#1087`, `#1089`, `#1090`, `#1091`) To `v1.8`

The following tracks are formally deferred from `v1.7.0` to `v1.8` behind explicit contract revisions and empirical `v1.7` pilot evidence:

- **GitHub Check Run migration:** Migrating `code-mower/gate` from a commit status to a GitHub Check Run is deferred to Phase 2A (`v1.8`) under an explicit migration and branch-protection transition contract revision so `v1.7` introduces zero breaking gate changes.
- **Durable persistence, CAS leases, and autonomous Operator loops ([#1087](https://github.com/codemower-ai/code-mower/issues/1087), [#1090](https://github.com/codemower-ai/code-mower/issues/1090), [#1091](https://github.com/codemower-ai/code-mower/issues/1091)):** Deferred to `v1.8` as *earned state*. Consistent with [Operator contract v1](operator-contract-v1.md), autonomous Operator-initiated dispatch (`#1091`) is **not** performed in `v1.7` without durable persistence; Code Mower will introduce minimal single-tenant SQLite/Postgres persistence (`#1087`) implementing `#1101` compare-and-swap lease epochs, fencing tokens, durable action intents, and cumulative budget reservation before enabling `#1090`/`#1091` (and only if `v1.7` pilot logs demonstrate concrete limits of DB-free webhook + polling reconciliation plus owner-initiated dispatch, such as multi-round autonomous fix loops, cross-repo budget enforcement, or duplicate dispatch).
- **Private remote Board ([#1089](https://github.com/codemower-ai/code-mower/issues/1089)):** Deferred to `v1.8` alongside conditional stateful Operator projections (`code_mower.operatorProjection.v1`). In `v1.7`, the local macOS `launchd` Board daemon receives maintenance fixes only and is superseded in new guidance by concise status summaries and static snapshots until one hosted/private remote Board URL ships in `v1.8`.

### 2.4 Formally Freeze New Bespoke Per-Provider Local CLI Bash Wrappers

Effective upon acceptance of this ADR (2026-12-07, Owner Checkpoint 0):

- **No new bespoke per-provider local CLI bash wrappers** (such as new `run_<provider>_audit_pr.sh` scripts or one-off shell parsing wrappers) may be added to `src/code_mower/templates/product-support/` or repository tooling.
- Existing maintained local wrappers (`codex`, `claude`, opt-in `devin-cli`) remain supported for security and reliability maintenance during `v1.6.x`/`v1.7`, with no new provider-specific bash choreography.
- Any new CLI-only provider MUST integrate via the shared ACP v1 stdio client contract (`#1115`–`#1116`, see [ACP Bridge Spike](acp-bridge-spike.md)).
- Any new cloud provider MUST integrate via a normalized async API/webhook adapter enforcing exact-`HEAD` SHA binding and closed verdict/metadata schemas.

## 3. Phase 0B Empirical Spike (2–3 Days) — Mandatory Exit Criteria

Before Wave 1B `v1.7` adapter implementation begins, a single-owner 2–3 day empirical spike MUST evaluate three concrete unknowns and publish a sanitized spike report (no credentials, raw diffs, or private transcripts) recording a **GO**, **SCOPED-GO**, or **NO-GO** verdict for each criterion:

| Spike Track | Live Verification Procedure | Mandatory Exit Criteria (Pass / Scope / Fail) |
| :--- | :--- | :--- |
| **1. Cloud Reviewer Exact-`HEAD` SHA, Model/Cost & Devin Bots Attribution** | Probe live PR reviews from **Claude Code Review / `.claude/approvals.yml`**, **Codex GitHub review**, **Devin Review API**, and **Capy Review** against controlled PR commits (including a follow-up push invalidating an earlier head), and probe **Devin Bots API v3** session metadata. | **Pass (merge-eligible candidate):** Provider review payload deterministically exposes a verifiable commit SHA matching `pr.head.sha` (unbound or stale-head comments fail closed) AND exposes model identifier plus cost/usage metadata (or explicitly yields `unknown` without fabrication). **Devin Bots attribution check:** Confirm whether **Devin Bots API v3** exposes per-PR bot/session IDs and ACU spend attribution cleanly for `v1.8` cost-per-merged-PR accounting. **Fail / Scope:** Any reviewer lacking verifiable exact-`HEAD` binding stays informational-only and is blocked from merge authority. |
| **2. Capy Build + Non-Capy Cross-Vendor Gate Trial** | Dispatch 2–3 bounded real tasks via Capy Captain on a pilot repository and gate the resulting PRs with an independent non-Capy reviewer (Codex and/or Claude). | **Pass:** Capy produces isolated single-writer PR branches with attributable builder provenance, coexists cleanly with `code-mower/gate` and repository checks, and confirms whether Capy review/thread metadata is structured enough for calibration ingestion. **Cross-vendor invariant:** Confirm a Capy-authored PR cannot clear merge authority on Capy Review alone. **Scope:** If Capy review metadata is unsuitable, onboard Capy strictly as a cloud builder lane (or defer if overlap outweighs value). |
| **3. Linux Container Auth Parity & Codex Headless Auth (`#1086`)** | Validate non-interactive auth inside the non-root Linux container image. `CLAUDE_CODE_OAUTH_TOKEN` was already verified headless in GitHub Actions on 2026-12-07 (per-person binding); confirm identical container parity AND test **Codex headless authentication and billing posture** (API key vs. subscription/OAuth without browser/keychain access). | **Pass:** Publish an explicit provider auth matrix for the Linux container showing exact env-var / secret requirements, billing track (metered API vs. subscription), and non-interactive failure behavior. **Scope:** `#1086` and `#1115`–`#1116` ship in `v1.7` supporting **only** providers verified headless in the container; any provider requiring interactive browser/keychain login is explicitly excluded from container support. |

## 4. Issue And Phase Mapping

| Issue(s) | Original `#1096` Placement | Re-Scoped Placement | Notes |
| :--- | :--- | :--- | :--- |
| [#1085](https://github.com/codemower-ai/code-mower/issues/1085) / [PR #1101](https://github.com/codemower-ai/code-mower/pull/1101) | `v1.7.0` contract | **Frozen (retained)** | Normative schema and semantic contract in [Operator contract v1](operator-contract-v1.md) |
| [#1088](https://github.com/codemower-ai/code-mower/issues/1088) | `v1.7.0` foundation | **`v1.7.0` Priority 1** | DB-free resident GitHub App webhook + mandatory periodic polling reconciliation (`--once` supported); minimal permissions (never `contents: read`/`write`, client-boundary `patch` stripping); idempotently publishes `code-mower/gate` commit status (never merges) under the Wave 1A versioned `post_bounded_status` contract addendum |
| Thin MCP server | *New (v2 synthesis)* | **`v1.7.0` Co-priority** | Exposes existing JSON CLI surface natively to host agents |
| [#1086](https://github.com/codemower-ai/code-mower/issues/1086), [#1115](https://github.com/codemower-ai/code-mower/issues/1115)–[#1116](https://github.com/codemower-ai/code-mower/issues/1116) | `v1.7.0` foundation / optional ACP | **`v1.7.0` Co-priority (auth-scoped)** | Single Linux ACP container (`doctor --container`) + shared ACP v1 stdio client and validated results, scoped to Phase 0B verified headless-auth providers |
| [#1092](https://github.com/codemower-ai/code-mower/issues/1092)–[#1094](https://github.com/codemower-ai/code-mower/issues/1094) | `v1.7.0` providers | **`v1.7.0` Cloud lanes** | Owner- or host-agent-initiated single-shot cloud builder dispatch and head-bound review ingestion (**Devin Bots** / Devin API v3, Codex Cloud, Claude Cloud, Antigravity, conditional Capy) with strict cross-vendor author exclusion (autonomous Operator dispatch stays deferred to `#1091`) |
| [#1117](https://github.com/codemower-ai/code-mower/issues/1117)–[#1118](https://github.com/codemower-ai/code-mower/issues/1118) | `v1.7` optional ACP | **`v1.7` / `v1.8` optional** | Optional Factory Droid / Qwen compatibility pilots and pinned registry onboarding after `#1115`–`#1116` |
| [#1095](https://github.com/codemower-ai/code-mower/issues/1095) | `v1.7.0` release | **`v1.7.0` Release qualification** | Laptop-off pilot across two repositories, missed-webhook polling recovery check, and enabled/disabled ACP posture checks |
| [#1087](https://github.com/codemower-ai/code-mower/issues/1087), [#1089](https://github.com/codemower-ai/code-mower/issues/1089), [#1090](https://github.com/codemower-ai/code-mower/issues/1090), [#1091](https://github.com/codemower-ai/code-mower/issues/1091) | `v1.7.0` persistence / Board / runtime | **Deferred to `v1.8` (conditional)** | Earned only if `v1.7` pilot evidence demonstrates limits of DB-free reconciliation; Check Run migration also deferred to `v1.8` behind explicit contract revision |

## 5. Consequences, Risks, And Re-Evaluation Triggers

### Positive Consequences

- **Immediate laptop-off merge reliability:** Eliminates Actions `pull_request_target` / label-bus fragility and removes the macOS runner from the critical path for cloud-lane repositories in weeks rather than quarters.
- **Zero breaking gate migration in `v1.7`:** Keeping `code-mower/gate` as a commit status lets promoted repositories adopt the `#1088` GitHub App without rewriting required status checks.
- **Minimal security blast radius:** Omitting `contents: read` and `contents: write` on the `#1088` GitHub App prevents general repository content reads, clones, pushes, and merges at the GitHub permission layer, while mandatory client-boundary `patch` stripping enforces the metadata-only boundary for `pull_requests: read` responses.
- **Lower maintenance surface:** Freezing bespoke per-provider bash wrappers stops adapter sprawl before `v2.0` simplification.

### Trade-Offs And Mitigations

- **No autonomous Operator dispatch or multi-round fix loop state in `v1.7`:** Without `#1087`, the `#1088` merge bar is strictly an idempotent status evaluator deriving `code-mower/gate` truth from live GitHub metadata on every webhook and polling sweep rather than tracking multi-step durable intents. *Mitigation:* Keep `v1.7` builder dispatch strictly owner- or host-agent-initiated (CLI/MCP/existing authorized Slack command) with human review and merge, defer autonomous `#1091` Operator dispatch until `#1087` durable intents/leases are implemented, and evaluate persistent state at the Phase 2A (`v1.8`) gate.
- **Webhook delivery gaps:** GitHub does not guarantee automatic webhook redelivery. *Mitigation:* Periodic polling reconciliation is a mandatory Day-1 feature of `#1088`, verified in `#1095` by simulating a dropped webhook.
- **Subscription vs. metered auth friction in containers:** Some CLI subscriptions restrict non-interactive Linux container login. *Mitigation:* Phase 0B verifies headless auth empirically before Wave 1B coding, and metered cloud lanes remain the zero-infra default.

### Explicit `v1.8` Promotion Triggers

Re-open `#1087` / `#1089` / `#1090` / `#1091` in Phase 2A only when `v1.7` pilot evidence records at least one of:

1. Repeated multi-round autonomous fix loops requiring durable idempotency and compare-and-swap lease fencing across restarts;
2. Hard cross-repository daily/run spend caps that cannot be enforced accurately without durable cumulative reservation counters; or
3. Multi-repository team visibility needs that static summaries cannot satisfy, justifying one authenticated remote metadata-only Board (`#1089`) aligned with [Commercial Boundary](commercial-boundary.md).

## 6. Owner Checkpoint 0 Approval Checklist

Owner Checkpoint 0 sign-off was approved on 2026-12-07 ([PR #1146](https://github.com/codemower-ai/code-mower/pull/1146)), putting this ADR (including the Section 2.4 wrapper freeze) into effect:

- [x] Keeping [Operator contract v1](operator-contract-v1.md) (`#1101`) as the normative schema contract, with a mandatory Wave 1A versioned contract addendum defining the narrow DB-free exception solely for idempotent `code-mower/gate` commit-status publication (`post_bounded_status`) before `#1088` implementation begins;
- [x] Splitting `#1096` so `#1088` (DB-free resident GitHub App webhook + mandatory periodic polling reconciliation acting as an idempotent `code-mower/gate` commit-status evaluator with minimal permissions—never `contents: read` or `contents: write`—enforcing client-boundary `patch` stripping and keeping human-approved/human-performed merges mandatory in the `v1.7` pilot), thin MCP server, owner-initiated cloud lanes, and one auth-scoped Linux ACP container (`#1086`, `#1115`–`#1116`) ship first in `v1.7`;
- [x] Deferring Check Run migration and `#1087` / `#1089` / `#1090` / `#1091` to `v1.8` behind explicit contract revisions and `v1.7` pilot evidence;
- [x] Freezing new bespoke per-provider local CLI bash wrappers; and
- [x] Executing the 2–3 day Phase 0B empirical spike against the exit criteria in Section 3 before Wave 1B adapter implementation.
