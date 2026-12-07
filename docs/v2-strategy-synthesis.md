# Code Mower v2 Strategy Synthesis And Roadmap

**Baseline and live status (Dec 7, 2026):** Latest published release is `v1.6.1`. On `main`, `#1135` (Antigravity orchestrator), `#1137`–`#1141` (workflow fixes), Wave 0A fixes (`#1142` via `#1147`, `#1136` via `#1145`, `#1126` via `#1144`, `#1125` via `#1148`, Python 3.14 HTTP leak via `#1150`), and the accepted `#1096` re-scope ADR ([ADR-1096](adr-1096-operator-rescope.md), PR `#1146`, Status: Accepted) are already merged. Remaining Wave 0A items before cutting `v1.6.2` are `#1153` (gate N+1 rate-limit fix and per-PR concurrency) and this strategy synthesis refresh. `#1151` (`doctor` public-repo `pull_request_target` check) and `#1152` (sanitized findings summary and MCP `audit_verdict_get`) are filed and tracked.

**Controlling document note:** Where this synthesis and the accepted ADR ([ADR-1096](adr-1096-operator-rescope.md)) differ on `v1.7` Operator or merge-authority semantics, **the accepted ADR controls**.

> **Approved Strategic Direction (Dec 7, 2026):** Across multi-agent review passes (Grok Bot, Claude Code, Devin, ChatGPT/Codex, Antigravity, and Muse), the converged thesis is: **execution plumbing is commoditizing, while portable, independently enforced review policy and inspectable repository-specific evidence are appreciating.** Four foundational decisions are locked:
> 1. **Split `#1096` (per accepted [ADR-1096](adr-1096-operator-rescope.md)):** Ship `#1088` (DB-free GitHub App webhook + periodic reconciliation **gate evaluator** publishing `code-mower/gate`) plus a **read-first MCP server** in `v1.7`; defer autonomous paid dispatch, Check Run migration, and durable persistence (`#1087`/`#1090`/`#1091`) to `v1.8` behind explicit contract revisions and `v1.7` pilot evidence.
> 2. **Run a strict empirical Phase 0B spike (4–5 days / ~1 week)** validating exact-`HEAD` SHA binding, model/harness provenance, zero-lease vendor fix-loop constraints (including mixed-authorship and bot-PR rules), Capy build-vs-integrate fit, and headless container auth before writing `v1.7` adapters.
> 3. **Dual-track billing posture:** Metered cloud lanes are the zero-infra default; ship **one Linux ACP container (`#1086` + `#1115`)** as an independent `v1.7` track (non-blocking for the first cloud-only pilot, contingent on Phase 0B headless-auth verification).
> 4. **Ship `v1.6.2` independently of Phase 0B research:** Finish `#1153` and this roadmap sync PR (with `#1125` already merged via PR `#1148`), cut `v1.6.2`, move the owner-compute audit runner off the developer laptop onto a dedicated always-on runner host as a temporary bridge (with explicit retirement criteria), then run Phase 0B cleanly.

---

## 1. Strategic Consensus And Architectural Fork Resolutions

### Core Strategic Principles

1. **Execution is a utility; portable, independently enforced review policy and inspectable per-repo evidence are the moat.** Cloud agents and native swarms (Antigravity `/swarm` + Remote Agents, Claude Code Cloud / **Claude Ship PR Steward**, Codex Cloud / Agents API, **Devin Bots**, Capy Captains, **Grok Build 2.0 Projects/Coordinators** [formerly Cursor], and Factory Missions) now own laptop-off execution. Notably, Anthropic's **Claude PR Steward** explicitly declines PR approvals, branch-protection edits, status/check-run writes, and tag pushes—leaving branch protection open by design—while public engineering write-ups of internal agent factories (e.g., OpenAI's Performance Factory post and Pragmatic Engineer's overview, treated as corroborating external practice rather than formal proof) highlight the same bottleneck: human review and merge trust. Code Mower's durable value proposition is stated neutrally and concretely: **portable, independently enforced cross-vendor review policy, exact-`HEAD` SHA binding, and inspectable repository-specific calibration evidence**, not merely routing to a second model inside one vendor's closed loop.
2. **Retire the laptop as the control plane.** Local machines remain optional consoles or workers, never load-bearing for status evaluation, review evidence retrieval, or merge gating.
3. **Do not build a Docker/microVM compute farm.** Competing with Firecracker-backed vendor clouds is an infrastructure trap. Containers belong as *packaging* (one optional fallback container for CLI/ACP lanes), not a hosted compute business.
4. **Shrink operational complexity systematically.** Measure simplification by user-facing outcomes—**setup time (under 15 minutes), configuration decisions, installed workflow count (0–2 for cloud-only adopters), failure recovery effort, and onboarding documentation path**—rather than arbitrary internal module counts. Start simplifying onboarding and visibility in `v1.7`, and retire legacy plumbing (`launchd` Board daemon, Mac LaunchAgent runner, bespoke CLI wrappers) only after replacement paths are proven.
5. **Treat vendor swarms as black-box builders below the gate.** Never rebuild swarm internals or add swarm-specific lane types: Antigravity `/swarm` is intra-lane parallelism (or multi-PR fan-out) landing on the existing `#1135` Antigravity lane. Its internal `@verifier` (same harness/vendor, ephemeral board posts unbound to head SHAs, elevated permissions in remote mode) never substitutes for `code-mower/gate`.

### Resolved Architectural Forks

| Architectural Fork | Resolution | Rationale And Guardrail |
| :--- | :--- | :--- |
| **1. Stateful `#1096` Operator vs. DB-Free Gate** | **Split per accepted [ADR-1096](adr-1096-operator-rescope.md):** DB-free GitHub App **gate evaluator** (`#1088`) in `v1.7`; durable autonomous dispatch (`#1087`/`#1090`/`#1091`) deferred to `v1.8` as earned state. | Grounded in verifiable GitHub mechanics: Actions label-bus fragility (`#1130`–`#1134`), no automatic webhook redelivery, Dec 2 `pull_request_target` public-repo default block (`#1151`), and 1,000/hr `GITHUB_TOKEN` exhaustion (`#1153`). Explicitly separates **DB-free status evaluation** (authorized via a Wave 1A versioned `post_bounded_status` addendum) from **paid autonomous dispatch** (which retains `#1101` durable-intent/budget guarantees). |
| **2. LLM Token Routing vs. Lane Policy** | **No LLM router; yes policy-driven lane selection.** | Model routing is commoditizing; letting repository policy select qualified lanes by task class using calibration scorecards compounds Code Mower's moat. |
| **3. MCP Surface ("ACP in, MCP out")** | **Read-first MCP server in `v1.7`.** | Ship read-only tools first (`lanes_status`, `gate`, `audit_verdict_get` `#1152`, `calibration_report`, `doctor`). Any mutation tool requires verified caller identity, explicit authorization, and idempotency; **`decide` stays strictly human/owner-authority-only** (builders can never waive their own blocking findings). |
| **4. Subscription vs. Metered Billing** | **Dual-track:** metered cloud lanes (default) + one independent Linux ACP container (`#1086`/`#1115`). | Pro/Max/Plus subscriptions do not cleanly transfer into metered cloud APIs; supporting both without coupling the container to the first cloud-only pilot keeps delivery fast and honest. |
| **5. Board & Visibility Migration** | **Minimal hosted status/decision view alongside `v1.7` App; gradual retirement of local Board.** | Do not kill existing local Board installations until a useful replacement exists; evolve from rich Check Run / hosted read-only metadata view to one authenticated remote Board URL (`#1089`). |
| **6. Policy Import & Calibration** | **Cautious semantic translation + complete calibration metrics + automatic demotion.** | Importing `.claude/approvals.yml` requires explicit semantic translation with preview (Anthropic allows authors to count toward required seats); `AGENTS.md` informs routing/risk ONLY and **never enters blind reviewer context**. Calibration pairs FP/human-agreement with known-defect recall controls, sample counts, and uncertainty bounds. |

---

## 2. Target Architecture (`v1.7` → `v2.0`)

```mermaid
flowchart LR
    PR["GitHub PR Events (Webhooks + Periodic Reconciliation Sweep)"] --> GateApp["v1.7 DB-Free Gate Evaluator App (#1088: Statuses Only, Serialized per Head SHA)"]
    Agents["Host Agents (Antigravity / Claude / Codex / Devin / Capy)"] --> MCP["Read-First MCP Server (Status + #1152 Findings + Diagnostics)"]
    MCP --> GateApp
    Builders["External Cloud Builders / Swarms / Optional ACP Container"] --> PR
    PR --> PreGate["Deterministic Pre-Gate (CI Green + Scope + File-Level Test Checks)"]
    PreGate --> Rev["Independent Cross-Vendor Reviewers (All Commit Authors Excluded)"]
    Rev --> GateApp
    GateApp --> Status["code-mower/gate Commit Status (v1.7) -> Check Run (v1.8)"]
    GateApp --> Telemetry["Metadata-Only Telemetry (Calibration + Cost Taxonomy + Hosted Status View)"]
```

*Boundary clarity:* In `v1.7`, the `#1088` GitHub App **only evaluates evidence and publishes `code-mower/gate`** (plus serves minimal read-only visibility and MCP diagnostics). Paid autonomous dispatch, multi-round retry leases, and cumulative spend enforcement require durable intent ([Operator contract v1](operator-contract-v1.md)) and remain deferred to `v1.8` unless proven necessary.

---

## 3. Approved Execution Roadmap: Current State (`main`) → `v2.0`

Concurrency tags:

- **`serial / contract-first`**: Single-owner architect/release work (frozen before fanning out).
- **`swarm-eligible (parallel-ok)`**: Independent, non-overlapping PRs built concurrently in isolated worktrees, then audited independently by qualified non-author reviewers (for example, Codex and Claude when Antigravity is the builder) via Code Mower.

### Phase 0: `v1.6.2` Release And Empirical Contract Spike *(Weeks 1–2)*

*Goal: Ship `v1.6.2` cleanly (decoupled from provider research), run a realistic ~1-week empirical spike, and lock Wave 1A contracts on verified facts.*

| Wave | Workstream | Issues / Scope & Status | Mode |
| :---: | :--- | :--- | :--- |
| **0A** | `v1.6.2` Bugfixes, Docs & ADR | **Merged on `main`:** `#1142` (PR `#1147`), `#1136` (PR `#1145`), `#1126` (PR `#1144`, refreshing [Current State And Roadmap](current-state-and-roadmap.md)), `#1125` (PR `#1148`, release-event candidate binding), Python 3.14 HTTP leak (PR `#1150`), and [ADR-1096](adr-1096-operator-rescope.md) (PR `#1146`, Accepted). **Remaining Wave 0A items:** `#1153` (short-circuit stale-SHA lookups in `audit_labeler_lib.py` + per-PR concurrency in `code-mower-gate.yml`) and this strategy synthesis refresh. *(Tracked for post-`v1.6.2` / `v1.7`: `#1151` `doctor` public-repo `pull_request_target` check, `#1152` structured findings + MCP read.)* | `swarm-eligible` |
| **0C** *(before 0B)* | Cut `v1.6.2` & Always-On Runner Bridge Cutover | Release qualification, tag `v1.6.2`, publish PyPI/GitHub Release, regenerate downstream workflows on pilot repositories, and clear dependency updates. Move the owner-compute self-hosted audit runner from a developer laptop to a dedicated always-on runner host (with read-only verdict access). **Explicit sunset criterion:** retire this self-hosted bridge once `v1.7` cloud lanes or the Linux ACP container cover those audit lanes so it does not become the next load-bearing laptop. | `serial-release` |
| **0B** *(4–5 days / ~1 wk)* | Empirical Contract Spike | Probe on a pilot repository: **(1) Exact-`HEAD` SHA, model/harness provenance, cost/usage metadata & policy schema** for Claude Ship (`Code Review`, `.claude/approvals.yml` shipped public-beta schema), Codex GitHub review, Devin Review API, Grok Build Cloud/Bugbot (routed model under "Auto" + Origin interop), and Capy Review — confirming verifiable `commit_id == pr.head.sha` plus model and cost/usage metadata (or explicit `unknown` without fabrication where omitted) and confirming whether **Devin Bots API v3** exposes per-PR bot/session IDs and ACU/spend attribution cleanly for `v1.8` accounting; **(2) Zero-lease vendor fix-loop & mixed-authorship rules** (Claude `PR Steward` + Devin autofix consuming a temporary/manual sanitized structured-findings comment fixture modeled on `#1152` so Phase 0B produces go/no-go evidence without waiting on Wave 1B implementation — explicitly test `PR Steward`'s documented skip of bot-opened PRs, verify exclusive branch ownership guarantees, and define writer-handoff + **all-commit-author exclusion** so a vendor pushing fix commits cannot subsequently audit its own branch); **(3) Capy Captain build + non-Capy review loop**; **(4) Headless Linux container auth** (`CLAUDE_CODE_OAUTH_TOKEN` container parity + Codex headless auth posture). | `serial` (owner creds + live probe) |

- **Owner Checkpoint 0:** Accepted `#1096` Re-Scope ADR (**Done**, PR `#1146`); approve `v1.6.2` release tag; supply any trial credentials for Phase 0B spike; keep `#1096` GitHub epic issue synced with [ADR-1096](adr-1096-operator-rescope.md).
- **Exit Test:** `v1.6.2` published; `#1153` cuts Actions `GITHUB_TOKEN` burn by over 95%; Phase 0B spike report published with empirical go/no-go facts selecting the exact 2–3 lanes qualified for `v1.7`.

### Phase 1: `v1.7` — Laptop-Off Gate Evaluator, Accessible Findings, Read-First MCP And Narrow Cloud Pilot *(Weeks 3–8)*

*Goal: Prove one complete, failure-recovering laptop-off cloud workflow end-to-end before broadening provider count.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **1A** | Freeze `v1.7` Contracts & App Deployment | Lock schemas and operational boundaries for: **(a) `#1088` DB-free Gate Evaluator App** — preserve [Operator contract v1](operator-contract-v1.md) via [ADR-1096](adr-1096-operator-rescope.md)'s narrow versioned `post_bounded_status` addendum; specify **deployment target, App private-key custodian, failure mode** (`gate-health` alert + `--once` cron/Actions fallback), **serialized per-`(repo, pr_number, head_sha)` status publication** (preventing stale evaluation overwrites), **measured REST ETag + GraphQL point budgets** (verify 0-cost `304` behavior live; GraphQL has no `304`), and **explicit policy-access boundary** (`#1088` holds NO `contents: read` in `v1.7` — repository policy comes from App installation/control-plane config or signed CI-projected policy metadata, never private-repo content reads); **(b) Strengthened review identity & dedup key** `(repo_id, pr_number, head_sha, reviewer_lane_id, review_spec_hash, policy_hash, context_hash)` with mandatory **`model_id` + `harness_version`** evidence fields (explicit `"unknown"` if omitted, excluded from dedup key) and **all-commit-author exclusion**; **(c) `#1152` structured findings + read-first MCP contract** (strict human-only boundary on `decide`); **(d) single-container ACP interface (`#1115`)**. | `serial / contract-first` |
| **1B** | **Track 1:** DB-Free GitHub App Gate Evaluator & Minimal Hosted View | Re-scoped `#1088`: resident GitHub App (5,000 req/hr App installation token; minimal permissions: `statuses: write`, `pull_requests: read`, `issues: read`, `checks: read`, **no `contents: read` or `contents: write`**, mandatory client-boundary `patch` stripping per [ADR-1096](adr-1096-operator-rescope.md)) with webhooks + periodic reconciliation sweep + `--once` fallback (use `actions/create-github-app-token` only as a temporary bridge if legacy Actions workflows hit `403` rate limits during Wave 0B/1B). Publishes existing `code-mower/gate` commit status idempotently (no branch-protection migration). Collapses repository workflows to **0–2 for cloud-only adopters**. Enforces deterministic pre-gate invariants (CI green before paid review spend, exact-`HEAD` SHA binding, all-commit-author exclusion, scope/protected-path guard, file-level test-deletion checks — explicitly documenting that in-place assertion gutting is covered by the independent diff-reading reviewer or trusted CI test-count evidence, not metadata-only checks). Include a **minimal authenticated hosted status/decision page** alongside the App while keeping existing local Board supported during migration. | `swarm-eligible` |
| **1B** | **Track 2:** Narrow Qualified Cloud Lanes & `#1152` Findings Loop | Qualify **only the 2–3 builder/reviewer lanes that pass Phase 0B** (starting with 1 fully qualified owner-initiated hosted builder + independent reviewer pair, then a second combination — letting remaining vendors trail into `v1.7.x`). Implement `#1152` sanitized structured findings access so builders can retrieve blocking findings cleanly and push fix commits without manual copy-paste. Enforce all-commit-author exclusion across mixed-authorship fix loops (`builder:*` + commit/fix authors) and the Antigravity `/swarm` intra-lane boundary. | `swarm-eligible` |
| **1B** | **Track 3:** Read-First MCP Server | Expose read-only governance and diagnostic tools natively via MCP (`lanes_status`, `gate`, `audit_verdict_get` `#1152`, `calibration_report`, `doctor`). Defer mutation tools (`work_order_*`) until caller identity + idempotency are wired, and keep **`decide` strictly non-builder / owner-authority-only**. | `swarm-eligible` |
| **1B** | **Track 4:** Independent Linux ACP Container *(non-blocking)* | `#1086` + `#1115`–`#1117`: one official Linux container (`doctor --container`) + shared ACP v1 stdio client with **version-pinned Grok Build 2.0 CLI** as the #1 first ACP target ahead of Factory Droid/Qwen (scoped to Phase 0B verified headless-auth providers). Proceeds independently so container auth/packaging never delays the first cloud-only pilot. | `swarm-eligible` |
| **1C** | Integration, Negative-Path Pilot & `v1.7.0` Release | Wire tracks end-to-end, run laptop-off green + failure/fix-round pilot across two pilot repositories, cut `v1.7.0`. *(Per accepted [ADR-1096](adr-1096-operator-rescope.md) and [Operator contract v1](operator-contract-v1.md), unattended merging is excluded from the `v1.7` Operator pilot: a human approves and performs every `v1.7` pilot merge.)* | `serial-release` |

- **Owner Checkpoint 1:** Approve Wave 1A contracts (including App deployment target and key custodian), register/install the GitHub App on pilot repositories, and approve the `v1.7.0` release.
- **Exit Test (Green + Negative Failure-Loop):** With the developer laptop off, complete: (1) 2+ bounded tasks across 2 repositories reaching green CI + independent cross-vendor `code-mower/gate` PASS (surviving a simulated missed webhook via periodic reconciliation), **AND (2) a mandatory negative / fix-loop test:** dispatch a work order with a seeded defect (from the template-bug corpus) → verify `code-mower/gate` holds **RED** → builder retrieves structured findings via `#1152` / MCP → pushes a fix commit → independent reviewer re-audits the new `head_sha` → gate flips **GREEN**.

### Phase 2: `v1.8` — Calibration Flywheel, Honest Cost Reporting, Provider Breadth And Earned State *(Months 3–4)*

*Goal: Broaden qualified providers, turn cross-vendor telemetry into defensible calibration evidence, and add durable persistence only if `v1.7` proves it necessary.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **2A** | Telemetry, Check Run & Provenance Contracts | Freeze normalized cost taxonomy, mandatory `model_id`/`harness_version` calibration attribution, Check Run projection contract revision (`code-mower/gate` commit status → Check Run), and `#1087` go/no-go decision from `v1.7` pilot data. | `serial / contract-first` |
| **2B** | **Track 1:** Honest Cost Taxonomy & Guardrails | Report cost/latency per merged PR using four explicit buckets: **(1) actual incremental charges** (API/ACU), **(2) allocated subscription cost**, **(3) estimated usage value**, and **(4) unavailable telemetry**. Enforce hard per-run/per-day spend caps only on lanes with synchronous/reliable metering; use rate/attempt caps where billing telemetry is delayed or absent. | `swarm-eligible` |
| **2B** | **Track 2:** Complete, Backtest & Swarm Calibration | Pair **false-positive rate + human disposition agreement** with **known-defect recall controls, sample counts, and explicit uncertainty bounds** (preventing a silent reviewer from scoring well by reporting nothing). Adopt **spoiler-stripped backtest evals** (replay historical bugs/incidents with answer-revealing details stripped, grade verdict accuracy separately from summary quality, and run as a pre-rollout regression gate before promoting any harness or model change). Add **Orchestration / Swarm Value Reports** comparing qualified lanes (`Devin Bots`, `Claude PR Steward`, `Grok Build Coordinators`, `Capy Captains`, `Antigravity /swarm`, direct Claude/Codex) on cost-per-merged-PR, fix rounds, human minutes, and verifier-to-builder capacity ratio. | `swarm-eligible` |
| **2B** | **Track 3:** Outcome, Provenance, Provider Breadth & "Needs You" UX | Broaden remaining qualified `v1.7.x` providers; add reproducible bug-test / acceptance-criteria verification hooks + optional **Git AI provenance** adapter; build a **cross-vendor "Needs You" decision inbox** surfacing only human decisions, missing credentials, and budget/attempt stops. | `swarm-eligible` |
| **2B** | **Track 4:** Conditional Stateful Operator & Remote Board | *Promoted independently per [ADR-1096](adr-1096-operator-rescope.md) when `v1.7` pilot evidence triggers at least one criterion:* **(a) Durable persistence (`#1087`)** for hard cross-repository daily/run spend caps requiring durable cumulative reservation counters, or to back **autonomous fix-loop/dispatch (`#1090`/`#1091`)** when repeated multi-round fix loops require durable idempotency and `#1101` CAS lease fencing across restarts (evaluating whether vendor fix-loop engines such as `Claude PR Steward`, `Devin Bots`, `Capy Captains`, or `Grok Build Coordinators` already cover bounded fix loops before building bespoke loops); **(b) Authenticated remote metadata-only Board (`#1089`)** independently if multi-repository team visibility needs exceed static summaries (aligned with [Commercial Boundary](commercial-boundary.md)), enabling clean retirement of the local `launchd` Board daemon. | `swarm-eligible` (conditional) |
| **2C** | External Pilot & `v1.8.0` Release | Two-week unattended soak across 3 repositories, publish self-calibration scorecard, onboard 1–2 external pilot repositories without a Mac runner, cut `v1.8.0`. | `serial-release` |

- **Owner Checkpoint 2:** Decide go/no-go on conditional stateful Operator (`#1087`/`#1089`) based on `v1.7` pilot logs and review [Commercial Boundary](commercial-boundary.md) updates.
- **Exit Test:** Three repositories run issue-to-verdict unattended for two weeks across at least one cross-vendor cloud pair; published self-calibration scorecard (with recall controls and uncertainty bounds) plus cost-taxonomy report; 1–2 external pilots onboarded without a Mac runner.

### Phase 3: `v2.0` — Simplification, Portable Policy And Open Merge-Bar Standard *(Months 5–6)*

*Goal: Complete migrations and deprecations cleanly, cut cold onboarding under 15 minutes, and publish the open merge-bar specification.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **3A** | Policy, Permission & Deprecation Contract | Finalize `.code-mower/policy.yml` schema (including explicit resolution of private-repo policy delivery: either CI/CLI-attested policy projection keeping zero `contents: read`, or an explicitly audited single-file content-read scope), `.claude/approvals.yml` semantic translator spec (preview + unsupported-rule diagnostics + deliberate activation, never blind pass-through of author-seat counting), `AGENTS.md` routing-only boundary (strictly excluded from blind reviewer context), calibration-earned auto-approve **promotion AND automatic demotion contract**, and explicit deprecation manifest. | `serial / contract-first` |
| **3B** | **Track 1:** Primary-Journey Simplification | Collapse 51 commands to roughly **10 core commands** (`init`, `doctor`, `policy`, `dispatch`, `review`, `gate`, `calibrate`, `report`, `board`, `mcp`), optimizing user-facing complexity targets (setup time under 15 minutes, minimal config decisions, 0–2 workflows, clear failure recovery). | `swarm-eligible` |
| **3B** | **Track 2:** Plugin Unbundling | Move optional integrations (Graphify, Coworker, Jira, Slack, campaigns) into isolated extras/plugins with zero core-path coupling. | `swarm-eligible` |
| **3B** | **Track 3:** Legacy Retirement & Docs Pruning | Retire superseded Q1 plumbing (Mac LaunchAgent runner choreography, `claude-bounce`, local `launchd` Board daemon, unmaintained bespoke CLI wrappers) once hosted/container replacements are proven; archive roughly 60 historical per-release docs out of `docs/`. | `swarm-eligible` |
| **3B** | **Track 4:** Portable Policy & Open Spec | Ship `.code-mower/policy.yml` with `.claude/approvals.yml` semantic translator + `AGENTS.md` routing-only import, risk-proportional review depth culminating in **calibration-earned automated approval with automatic demotion** *(low-risk codebase paths may opt into automated approval only after published per-repo calibration clears an owner-set bar including recall controls and an explicit versioned contract revision authorizes it, automatically reverting to human-mandatory on escaped defects, calibration drift, or uncalibrated model/harness rollout; high-risk paths stay human-mandatory)*, and publish the vendor-neutral merge-bar spec + hosted metadata-only Board feed for CodeMower.com. | `swarm-eligible` |
| **3C** | `v2.0.0` Release | Full gate-logic qualification, cold-install rehearsal (under 15 minutes to first gated PR), cut `v2.0.0`. | `serial-release` |

- **Owner Checkpoint 3:** Sign off on breaking removals/deprecations and the auto-approve promotion/demotion contract, and publish `v2.0.0` plus the open merge-bar spec.
- **Exit Test:** Cold adopter installs the GitHub App, commits one `.code-mower/policy.yml`, and gets their first cross-vendor gated PR (including one blocked-and-fixed round) in **under 15 minutes** with zero local CLI install; at least one external team adopts the open merge-bar spec.

---

## 4. Operating Model And Merge-Authority Boundaries

### Where Parallel Swarms Fit — And Where Work Stays Serial

- **Use parallel workers for `swarm-eligible (parallel-ok)` Waves (`0A`, `1B`, `2B`, `3B`):** Each wave has cleanly bounded, non-overlapping PR tracks in isolated worktrees, audited independently by qualified non-author reviewers (for example, Codex and Claude when Antigravity is the builder) via Code Mower.
- **Keep `serial / contract-first` and `serial-release` Waves single-owner (`0B`, `0C`, `1A`, `1C`, `2A`, `2C`, `3A`, `3C`):** Freezing schemas/ADRs, running live vendor API probes, and cutting releases require one cohesive owner and strict ordering.
- **Dogfood independent verification:** Every builder PR carries its builder provenance trailer and requires green CI plus independent cross-vendor audits via Code Mower's attested audit loop.

### Merge-Authority And Owner Checkpoint Rules (Aligned With Accepted [ADR-1096](adr-1096-operator-rescope.md))

1. **`v1.7` Pilot And Product Rule (Controlling via [ADR-1096](adr-1096-operator-rescope.md)):** Unattended merging is explicitly excluded from the `v1.7` Operator pilot: every `v1.7` pilot merge is **approved and performed by a human** unless a future versioned revision of [Operator contract v1](operator-contract-v1.md) authorizes unattended merging. The `#1088` App never holds merge authority or `contents: write`. (Outside the `v1.7` Operator pilot, repositories that separately enable `v1.6.1`'s opt-in `code-mower:auto-merge` workflow retain live label re-verification inside that separate repository workflow, never inside `#1088`.)
2. **Hard Carve-Out Against Autonomous Self-Merge:** Even during owner-authorized maintenance waves on this repository, **PRs touching contracts, ADRs, workflows, permissions, security boundaries, or the gate's own code are NEVER auto-merged** regardless of green checks—they always require explicit owner review and manual merge.
3. **Batched Owner Checkpoints:** Pause explicitly for (a) every contract/ADR/policy schema, (b) external credentials / GitHub App registration and key custody, (c) release tags (`v1.6.2`, `v1.7.0`, `v1.8.0`, `v2.0.0`), and (d) any `CODE_MOWER_DECISION` ambiguity.

---

## 5. Remaining Empirical Unknowns And Commercial Boundary

| Open Unknown | Target Gate | Resolution Path |
| :--- | :--- | :--- |
| **1. Exact-`HEAD` SHA, Provenance, Cost Attribution, Bot-PR Limits & Fix-Loop Interop** | Phase 0B Spike | Probe Claude Ship (`Code Review`, `PR Steward` bot-PR skip & concurrency constraints, `.claude/approvals.yml` schema), Codex GitHub review, Devin Review/Bots/autofix (including Devin Bots API v3 per-PR bot/session IDs and ACU/spend attribution), Grok Build Cloud/Bugbot, and Capy Review on a live pilot repository. Verify `commit_id == pr.head.sha`, model/cost/usage metadata (or explicit `unknown` without fabrication), and all-commit-author exclusion; fail closed on unbound comments. |
| **2. Capy (`capy.ai`) Fit — Builder Lane vs. Overlap** | Phase 0B Spike | Dispatch 2–3 real tasks via Capy and gate the resulting PR with a non-Capy reviewer (Codex/Claude). Confirm whether Capy's review API and thread metadata support calibration. |
| **3. Headless Linux Container Auth (`#1086`)** | Phase 0B Spike | `CLAUDE_CODE_OAUTH_TOKEN` is verified headless in Actions (per-person binding, 2026-12-07). Confirm Linux container parity and verify Codex's headless auth/billing posture; keep container non-blocking for the first cloud-only `v1.7` pilot. |
| **4. App Deployment Target, Key Custody & Rate-Budget Math (`#1088`)** | Wave 1A Gate | Choose hosting target and key custodian, measure real REST ETag `304` + GraphQL point usage on active repositories, and specify `--once` fallback + `gate-health` staleness alerting. |
| **5. Stateful Operator & Remote Board Go/No-Go (`#1087`/`#1089`/`#1090`/`#1091`)** | Phase 2A Gate | Evaluate real `v1.7` pilot evidence against the independent [ADR-1096](adr-1096-operator-rescope.md) promotion triggers: durable persistence (`#1087`) for cross-repository spend caps or multi-round fix-loop state/CAS leases (`#1090`/`#1091`, weighing vendor fix-loop engines first), and authenticated remote metadata-only Board (`#1089`) independently if multi-repo team visibility exceeds static summaries. |
| **6. OSS vs. Commercial Boundary ([Commercial Boundary](commercial-boundary.md))** | Phase 2A Gate | Keep CLI, MCP server, policy engine, merge-bar spec, ACP container, and self-hosted GitHub App Apache-2.0; anchor CodeMower.com in managed GitHub App hosting, hosted metadata Board, cross-org calibration benchmarks, and enterprise controls. Target every engineering organization below mega-lab internal-factory resourcing (while recognizing frontier labs build bespoke internal factories and single-vendor platforms like Claude Ship, Devin Bots, Grok Origin, and GitHub compete with closed loops). |

---

## Appendix: Adopted Ideas And Review Ledger

Rather than editorial decimal scores, this ledger records the concrete ideas adopted across all review passes (initial six-way synthesis, follow-up vendor probes, and three-way adversarial review passes on this synthesis):

| Adopted Idea / Tightening | Primary Sources | Target Phase |
| :--- | :--- | :---: |
| Split `#1096` into DB-free `#1088` gate evaluator first; defer durable Operator (`#1087`–`#1091`) to earned state | Grok Bot, Claude Code, Muse, Codex | `v1.7` / `v1.8` |
| Expose Code Mower via **MCP ("ACP in, MCP out")**, read-first with human-only `decide` authority | Claude Code, Devin, Codex | `v1.7` |
| Narrow `v1.7` to 2–3 qualified lanes + mandatory **negative/failure-loop exit test** (`#1152` findings loop) | Claude Code, Codex, Devin | `v1.7` |
| Mandatory periodic reconciliation alongside webhooks + measured ETag/GraphQL budgets + `#1153` stale-SHA short-circuit | Grok Bot, Claude Code, Codex, Antigravity | `v1.6.2` / `v1.7` |
| Mixed-authorship **all-commit-author exclusion** + writer-handoff + `PR Steward` bot-PR skip probe | Claude Code, Codex | Phase 0B / `v1.7` |
| Strengthened dedup key `(repo_id, pr_number, head_sha, reviewer_lane_id, review_spec_hash, policy_hash, context_hash)` + mandatory `model_id`/`harness_version` evidence | Codex, Devin | `v1.7` / `v1.8` |
| Keep `contents: read = NONE` in `v1.7` App; resolve private-repo `.code-mower/policy.yml` explicitly in `v2.0`; document metadata-only test-integrity limit | Codex, Devin | `v1.7` / `v2.0` |
| Dual-track billing posture (metered cloud default + independent Linux ACP container with pinned Grok Build 2.0 CLI) | Claude Code, Devin, Grok Bot | `v1.7` |
| Complete calibration (FP + agreement + known-defect recall + uncertainty) + **spoiler-stripped backtest evals** + **fleet/swarm value reports** | Muse, Claude Code, Devin, Codex | `v1.8` |
| Explicit 4-bucket cost taxonomy + cross-vendor **"Needs You" decision inbox** + Git AI provenance | Devin, Claude Code, Codex | `v1.8` |
| `.code-mower/policy.yml` with cautious `.claude/approvals.yml` semantic translator + `AGENTS.md` routing-only blind-review boundary | Grok Bot, Codex, Devin | `v2.0` |
| Calibration-earned automated approval for low-risk paths paired with **contractual automatic demotion** on drift/escaped defects | Claude Code, Devin | `v2.0` |
| Explicit always-on runner bridge sunset criterion + ADR-aligned merge-authority carve-outs | Devin, Claude Code | `v1.6.2` / `v1.7` |
