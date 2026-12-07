# Code Mower v2 Strategy Synthesis And Roadmap

**Baseline evaluated:** `codemower-ai/code-mower` on `main` (`0efe3c7`, Dec 7, 2026 — `v1.6.1` published plus `#1135` owner-directed Antigravity orchestrator support and `#1137`–`#1141` workflow reliability fixes).  
**Inputs compared:** Grok Bot, Claude Code, Devin, ChatGPT/Codex, Antigravity, and Muse.

> **Approved Strategic Direction (Dec 7, 2026):** All six multi-model strategy reviews converged on the same core thesis: **execution plumbing is commoditizing, while vendor-neutral, head-bound, calibrated merge governance is appreciating.** Four foundational decisions are locked for the next chapter:
> 1. **Split `#1096`:** Ship `#1088` (DB-free resident GitHub App webhook + periodic polling reconciliation merge bar publishing the existing `code-mower/gate` commit status) plus a thin **MCP server** in `v1.7`; defer Check Run migration and `#1087`/`#1090`/`#1091` (durable daemon + remote Board) to `v1.8` behind explicit contract revisions and `v1.7` pilot evidence.
> 2. **Run a strict 2–3 day Phase 0 spike** validating exact-`HEAD` SHA binding, model/cost metadata, and Capy build-vs-integrate fit before writing `v1.7` adapters.
> 3. **Dual-track billing posture:** Metered cloud lanes are the zero-infra default; ship **one Linux ACP container (`#1086` + `#1115`)** in `v1.7` as a co-priority (contingent on Phase 0 headless-auth verification).
> 4. **Start Phase 0 immediately** on two parallel tracks: ship `v1.6.2` (`#1142`, `#1136`, `#1125`, `#1126`) while drafting the `#1096` re-scope ADR and running the cloud-review/Capy spike.

---

## 1. Alignment And Disagreement Across All Six Perspectives

### Strong Alignment (6/6 Consensus)

1. **Execution is a utility; governance is the moat.** Cloud agents and persistent manager-worker cloud orchestrators—with **Devin Bots** now joining **Capy Captains**, **Factory Missions**, and **Antigravity `/swarm` + Remote Agents** as the fourth heavily funded persistent manager-worker cloud orchestrator alongside Claude Code Cloud, Codex Cloud / Agents API, and Cursor Cloud—now own laptop-off execution. That convergence further validates splitting `#1096`: no single vendor can neutrally verify, calibrate, and gate other vendors' code.
2. **Retire the laptop as the control plane.** A developer's machine must become an optional console or cost-optimized fallback worker, never load-bearing for dispatch, review, or merge gating.
3. **Do not build a Docker/microVM compute farm.** Competing with Firecracker-backed vendor clouds is an infrastructure trap. Containers belong as packaging (one standard fallback container for CLI-only lanes) or a portable verification environment spec, not a hosted runtime business.
4. **Shrink the surface area dramatically.** Roughly 51 top-level commands, 275 Python modules, 149 docs, and 16–21 generated GitHub Actions workflows create an adoption wall. Collapse to roughly 8–10 core commands, freeze bespoke per-provider CLI wrappers, retire Mac runner / `claude-bounce` / `launchd` Board daemons, and move optional integrations (Graphify, Coworker, Jira, Slack, campaigns) behind clean plugin/extra boundaries.
5. **Treat vendor swarms as black-box builders.** Never rebuild swarm internals; dispatch bounded work orders and enforce single-writer-per-branch plus independent cross-vendor verification at PR time.

### Key Architectural Forks

| Architectural Fork | Camp A | Camp B | Converged Resolution |
| :--- | :--- | :--- | :--- |
| **1. Persistent `#1096` Operator vs. Lightweight Merge Bar** | **Devin, Antigravity, ChatGPT/Codex** (build persistent single-tenant Operator with durable store/leases; ChatGPT wants a narrow pilot after a Capy check) | **Grok Bot, Claude Code, Muse** (re-scope `#1096`; run a lightweight GitHub App / Actions merge bar and delegate execution to vendor clouds) | **Hybrid wins.** Scheduled Actions label-bus loops are brittle (`#1130`–`#1134`), and building full `#1086`–`#1091` upfront delays laptop-off value by months. Ship a **DB-free resident GitHub App webhook + periodic polling reconciliation service (`#1088`, also supporting `--once`)** publishing the existing `code-mower/gate` commit status first; earn durable state (`#1087`) later only for multi-round autonomous fix loops. |
| **2. Multi-Provider Active Routing** | **Antigravity, Muse, ChatGPT/Codex** (use calibration/cost telemetry to route work across providers) | **Claude Code, Grok Bot** (explicitly do not build a router; routing is commoditizing — stick to policy and scorecards) | **No LLM router; calibration informs lane selection.** Never build a token-level router. Let repository policy pick qualified lanes by task class using calibration scorecards. |
| **3. Code Mower as an MCP Server ("ACP in, MCP out")** | **Devin** (expose Code Mower's JSON surface natively to every host agent via MCP) | **All other 5** (missed it initially) | **Adopt in `v1.7`.** High value-per-engineering-hour multiplier; eliminates CLI shelling across Antigravity, Claude Code, Codex, Devin, Cursor, and Capy. |
| **4. Subscription vs. Metered Cloud Economics** | **Claude Code, Devin** (Pro/Max/Plus subscriptions do not cleanly transfer into metered cloud APIs or OAuth-unfriendly containers) | **Antigravity, Muse, ChatGPT** (glossed over billing mechanics; **Grok Bot** noted Capy's hybrid BYO-sub build / credit-billed review split) | **Support both tracks.** Zero-infra metered cloud lanes are the default onboarding path; one containerized ACP lane preserves subscription/BYO-CLI economics where auth permits. |
| **5. Board Architecture** | **Claude Code, Grok Bot** (retire `launchd` Board daemon; replace with summary + hosted read-only metadata view) | **ChatGPT/Codex, Devin** (keep live authenticated remote Board `#1089` for active operator control, distinct from CodeMower.com analytics) | **Phase it.** Retire the local `launchd` Board daemon; use rich status summaries and static snapshots in `v1.7`, graduating to one hosted read-only/private team Board URL in `v1.8`. |
| **6. Policy & Calibration Strategy** | **Grok Bot** (`.code-mower/policy.yml` importing `.claude/approvals.yml` & `AGENTS.md`); **Devin** (fleet/swarm calibration); **Claude** (Git AI provenance); **Muse** (bootstrap with FP rate + human agreement) | **Antigravity, ChatGPT** (general capability profiles and outcome verification) | **Combine all four.** Import existing repo rules instead of duplicating them; bootstrap calibration with FP rate + human agreement before bug corpora; level up to swarm/builder calibration and Git AI provenance. |

---

## 2. Relative Evaluation Of The Six Strategy Inputs

Each review was evaluated on a 10-point relative scale across **Repo Grounding**, **Market & Strategic Insight**, and **Actionability**.

| Rank | Reviewer | Grounding | Insight | Actionability | Overall | Standout Contribution | Primary Blind Spot |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- | :--- |
| **1** | **Grok Bot** | 9.5 | 9.0 | 9.0 | **9.1 / 10** | Deepest live Capy (`v0.11.0`) + repo audit; `.claude/approvals.yml` import; sharp `#1096` re-scope; quantified 30/90/180-day exit tests | Underestimates GitHub Actions workflow-bus fragility; missed MCP server and subscription billing friction |
| **2** | **Claude Code** | 9.5 | 8.5 | 8.0 | **8.6 / 10** | Strongest operational realism from dogfooding; caught subscription-vs-metered (`gh-aw`) trap; composable adoption modes; Git AI provenance | Initial input over-relied on scheduled Actions *(subsequent Phase 0 memo and review passes moved to `--once` + webhook/polling App)*; missed MCP |
| **3** | **Devin** | 9.0 | 8.8 | 8.0 | **8.4 / 10** | Two standout unique ideas: MCP server ("ACP in, MCP out") and fleet/swarm calibration; strong `#1101` lease and container-auth critique | Too deferential to building full `#1096` Operator upfront; light on late-2026 Capy / Approvals market shifts |
| **4** | **ChatGPT / Codex** | 8.0 | 8.5 | 7.8 | **8.1 / 10** | Flagged Capy Captains as an Operator-level overlap and made Build-vs-Integrate Priority #1; sharpest outcome-verification and review-dedup thinking | Abstract on concrete deletions/command diet; left Operator-vs-stateless tension soft; missed MCP |
| **5** | **Antigravity** *(initial reply)* | 8.5 | 7.5 | 7.5 | **7.7 / 10** | Cleanly separated Control vs. Compute Plane and targeted eliminating the 16–21 workflow Actions sprawl (validated by `#1130`–`#1134`) | Misidentified Capy initially; over-committed to full `#1096` Operator upfront; premature on active routing; missed MCP and `.claude/approvals.yml` |
| **6** | **Muse** | 5.0 | 8.8 | 7.2 | **7.4 / 10** | Strongest macro framing ("Own the veto, not the VM"), deterministic gate invariants, and external benchmark divergence notes *(Tenki F1 and Jules shutdown claims unverified independently)* | Did not inspect internal repo contracts/epics (`#1096`, `#1101`, `#1114`), proposing to rebuild already-shipped pieces |

---

## 3. Target Architecture (`v1.7` → `v2.0`)

```mermaid
flowchart LR
    Work["GitHub Issues / Labels / Slack"] --> Bar["Code Mower Merge Bar (GitHub App: Webhook + Polling Sweep)"]
    Agents["Host Agents (Antigravity / Claude / Codex / Devin / Capy)"] --> MCP["Code Mower MCP Server"]
    MCP --> Bar
    Bar --> Cloud["Cloud Builders & Swarms (Devin / Codex / Claude / Capy / Antigravity)"]
    Bar --> ACP["Optional 1-Image Linux ACP Container (BYO-CLI / Subscriptions)"]
    Cloud --> PR["Pull Request (Exact HEAD SHA)"]
    ACP --> PR
    PR --> Checks["Deterministic Pre-Gate (CI Green + Scope + Test Integrity)"]
    Checks --> Rev["Independent Cross-Vendor Cloud Reviewers"]
    Rev --> Gate["code-mower/gate Commit Status (v1.7) -> Check Run (v1.8)"]
    Gate --> Telemetry["Metadata-Only Telemetry (Calibration Scorecards + Cost/PR + Hosted Board)"]
```

---

## 4. Approved Execution Roadmap: Current State (`main`) → `v2.0`

Each phase is organized into **Waves** with explicit concurrency tags:

- **`serial / contract-first`**: Single-owner architect/release work (frozen before fanning out).
- **`swarm-eligible (parallel-ok)`**: Independent, non-overlapping PRs built concurrently in isolated worktrees, then audited independently by cross-vendor reviewers via Code Mower.

### Phase 0: `v1.6.2` — Reliability Patch, Spike & `#1096` Re-Scope *(Weeks 1–2)*

*Goal: Release the `#1130`–`#1135` fixes already on `main`, fix immediate blockers, validate cloud-review APIs empirically, and freeze the `v1.7` contract.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **0A** | Fix `v1.6.2` bugs | `#1142` (Codex audit `UNKNOWN`/`line=0` on PR decision registry), `#1136` (`doctor` `owner_override` parity), `#1125` (release-event candidate binding) | `swarm-eligible` (3 parallel PRs) |
| **0A** | Docs & ADR | `#1126` (refresh [Current State And Roadmap](current-state-and-roadmap.md) to `v1.6.1`/`v1.6.2` + `v1.7`–`v2.0` plan) + **`#1096` Re-Scope ADR** (freezing bespoke local CLI wrappers, splitting `#1088` ahead of `#1087`/`#1090`/`#1091`) | `serial / contract-first` |
| **0B** | 2–3 Day Empirical Spike | Probe (1) exact-`HEAD` SHA + model/cost metadata for Claude Code Review / `.claude/approvals.yml`, Codex GitHub review, Devin Review API, and Capy Review, plus whether **Devin Bots API v3** exposes per-PR bot/session IDs and ACU spend attribution cleanly for `v1.8` cost accounting; (2) Capy Captain build + non-Capy review loop on a pilot repository; (3) headless Linux container auth (`CLAUDE_CODE_OAUTH_TOKEN` already verified headless in Actions on 2026-12-07 — confirm container parity + Codex headless auth posture) | `serial` (owner creds + live probe) |
| **0C** | Cut `v1.6.2` | Release qualification, tag `v1.6.2`, publish PyPI/GitHub Release, regenerate downstream workflows on pilot repositories | `serial-release` |

- **Owner Checkpoint 0:** Approve `#1096` Re-Scope ADR, supply any trial credentials for the 2–3 day spike, and approve the `v1.6.2` tag.
- **Exit Test:** `v1.6.2` published; pilot repositories running `#1130`–`#1135` cleanly; spike report published with go/no-go facts for Capy, cloud-review exact-`HEAD` binding, and container auth.

### Phase 1: `v1.7` — Laptop-Off Merge Bar, Cloud Dispatch, MCP & ACP Container *(Weeks 3–8)*

*Goal: 100% laptop-off PR gating and cloud dispatch, zero Mac runner required for cloud lanes, native MCP ergonomics, and one clean container fallback.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **1A** | Freeze `v1.7` Contracts | Lock schemas for (a) DB-free resident GitHub App webhook + periodic polling reconciliation sweep (and `--once` mode) publishing the existing `code-mower/gate` commit status (`#1088`, preserving [Operator contract v1](operator-contract-v1.md)), (b) normalized cloud-review evidence + review deduplication key `(head_sha, policy_hash, context_hash)`, (c) MCP tool surface, (d) single-container ACP interface (`#1115`) | `serial / contract-first` |
| **1B** | **Track 1:** GitHub App Merge Bar | Re-scoped `#1088`: small off-laptop resident GitHub App (metadata-only permissions: `statuses: write`, `pull_requests`, `issues`, `checks: read` — never `contents: read`) with **mandatory periodic polling reconciliation sweep** from day one (GitHub never auto-redelivers failed webhooks). Publishes the existing `code-mower/gate` commit status (no breaking change to promoted repos). Collapses repo workflows to **0–2 for cloud-only adopters** (owner-compute audit repos retain the local-audit publication chain). Enforces deterministic pre-review & merge invariants (CI green before paid review spend, exact-`HEAD` SHA binding, author-excluded cross-vendor rule, scope/protected-path guard, no silently deleted/skipped tests, `code-mower:auto-merge` re-check) | `swarm-eligible` |
| **1B** | **Track 2:** Cloud Builders & Reviewers | First-class async dispatch & head-bound review ingestion for **Devin Bots** & Devin API v3 (`#1093`/`#1094` — extend `#1093` to trigger a Devin Bot via webhook/API v3 with compact issue/contract refs under the 200 KB payload cap so the Bot runs its internal build + browser-QA loop), Codex Cloud / Agents API, Claude Code Cloud / Action, Capy (if Phase 0 spike passes), and Antigravity Remote/Swarm; enforce strict author-exclusion at the merge bar (`builder:devin` Bot PRs cannot clear `code-mower/gate` on Devin Review alone and require independent exact-`HEAD` PASS verdicts from another vendor, just as Capy-authored PRs cannot clear merge authority on Capy Review alone) | `swarm-eligible` |
| **1B** | **Track 3:** Thin MCP Server | Expose existing JSON CLI surface (`lanes_status`, `gate`, `work_order_*`, `decide`, `calibration_report`, `doctor`) as a native MCP server ("ACP in, MCP out") | `swarm-eligible` |
| **1B** | **Track 4:** Single Linux ACP Container | `#1086` + `#1115`–`#1116`: one official Linux container (`doctor --container`) + shared ACP v1 stdio client for CLI-only / BYO-subscription lanes (scoped per Phase 0 auth spike); demote Mac LaunchAgent runner in docs to "cost-optimized local fallback" | `swarm-eligible` |
| **1C** | Integration, Pilot & `v1.7.0` Release | Wire tracks end-to-end, run laptop-off pilot across two repositories, cut `v1.7.0` | `serial-release` |

- **Owner Checkpoint 1:** Register/install the GitHub App on pilot repositories, review Wave 1A contracts, and approve the `v1.7.0` release.
- **Exit Test:** Dispatch 3 bounded issues across 2 repositories with the owner laptop off, and obtain green CI + independent cross-vendor `code-mower/gate` commit-status verdicts (surviving a simulated missed webhook via periodic reconciliation, plus Slack escalation via existing bridge when a human decision is needed).

### Phase 2: `v1.8` — Calibration Flywheel, Outcome Verification & Earned State *(Months 3–4)*

*Goal: Turn cross-vendor telemetry into compounding decision intelligence and add durable persistence only if `v1.7` proves it necessary.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **2A** | Telemetry, Check Run & Provenance Contracts | Freeze normalized cost-per-merged-PR schema, practical calibration metrics, Check Run projection contract revision (migrating `code-mower/gate` from commit status to Check Run safely), and `#1087` go/no-go decision from `v1.7` pilot data | `serial / contract-first` |
| **2B** | **Track 1:** Cost & Budget Caps | Normalize vendor units (tokens, ACUs, review credits, machine-minutes, subscriptions) into cost/latency per merged PR + hard per-run/per-day spend caps | `swarm-eligible` |
| **2B** | **Track 2:** Practical & Swarm Calibration | Bootstrap per-repo scorecards with **false-positive rate + human disposition agreement + escaped defects** (works on small repos immediately); add **Orchestration / Swarm Value Reports** comparing **Devin Bots**, Capy Captains, Antigravity `/swarm`, and direct lanes head-to-head on identical work orders (cost-per-merged-PR, fix rounds, and human minutes) | `swarm-eligible` |
| **2B** | **Track 3:** Outcome, Provenance & Cross-Vendor Escalations | Reproducible bug-test / acceptance-criteria verification hooks + optional **Git AI provenance** adapter for line-level authorship verification; model Board/Slack escalations around a **cross-vendor "Needs You" decision inbox** across Devin Bots, Capy, Antigravity, Claude, and Codex | `swarm-eligible` |
| **2B** | **Track 4:** Conditional Stateful Operator & Remote Board | *Earned only if `v1.7` pilot needs it:* minimal single-tenant SQLite/Postgres store implementing `#1101` CAS leases (`#1087`/`#1090`/`#1091`) + one authenticated remote Board URL (`#1089`), retiring the local `launchd` Board daemon | `swarm-eligible` (conditional) |
| **2C** | External Pilot & `v1.8.0` Release | Two-week unattended soak across 3 repositories, publish self-calibration scorecard, onboard 1–2 external pilot repositories without a Mac runner, cut `v1.8.0` | `serial-release` |

- **Owner Checkpoint 2:** Decide go/no-go on conditional stateful Operator (`#1087`/`#1089`) based on `v1.7` pilot logs and review [Commercial Boundary](commercial-boundary.md) updates.
- **Exit Test:** Three repositories run issue-to-verdict unattended for two weeks (including at least one cross-vendor cloud pair); published self-calibration & cost-per-merged-PR scorecard; 1–2 external pilots onboarded without a Mac runner.

### Phase 3: `v2.0` — Radical Simplification & Open Merge-Bar Standard *(Months 5–6)*

*Goal: Restore "read it in an afternoon" inspectability, cut onboarding under 15 minutes, and publish the open merge-bar spec.*

| Wave | Workstream | Issues / Scope | Mode |
| :---: | :--- | :--- | :--- |
| **3A** | Policy & Deprecation Contract | Finalize `.code-mower/policy.yml` schema (importing `.claude/approvals.yml` & `AGENTS.md`), open merge-bar/evidence spec, and explicit deletion manifest | `serial / contract-first` |
| **3B** | **Track 1:** Command & Module Diet | Collapse 51 commands to roughly **10 core commands** (`init`, `doctor`, `policy`, `dispatch`, `review`, `gate`, `calibrate`, `report`, `board`, `mcp`); target **under 100 core Python modules** | `swarm-eligible` |
| **3B** | **Track 2:** Plugin Unbundling | Move Graphify, Coworker, Jira, Slack, and campaigns into isolated extras/plugins with zero core-path coupling | `swarm-eligible` |
| **3B** | **Track 3:** Legacy Retirement & Docs Pruning | Remove retired Q1 plumbing (Mac LaunchAgent runner choreography, `claude-bounce`, local `launchd` Board daemon, unmaintained bespoke CLI wrappers); archive roughly 60 historical per-release docs out of `docs/` | `swarm-eligible` |
| **3B** | **Track 4:** Portable Policy & Open Spec | Implement `.code-mower/policy.yml` with `.claude/approvals.yml` + `AGENTS.md` import, calibration-backed risk-proportional review depth, and publish the vendor-neutral merge-bar spec + hosted metadata-only Board feed for CodeMower.com | `swarm-eligible` |
| **3C** | `v2.0.0` Release | Full gate-logic qualification, cold-install rehearsal (under 15 min to first gated PR), cut `v2.0.0` | `serial-release` |

- **Owner Checkpoint 3:** Sign off on breaking removals/deprecations and publish `v2.0.0` + open merge-bar spec.
- **Exit Test:** Cold adopter installs the GitHub App, commits one `.code-mower/policy.yml`, and gets their first cross-vendor gated PR in **under 15 minutes** with zero local CLI install; at least one external team adopts the open merge-bar spec.

---

## 5. Autonomous Execution Model

### Where Parallel Swarms Fit — And Where Work Stays Serial

- **Use parallel workers (`swarm-eligible` Waves `0A`, `1B`, `2B`, `3B`):** Each wave has 3–4 cleanly bounded, non-overlapping PR tracks built in isolated worktrees with dedicated local verification (`ruff`, `pytest`, `unittest`, `scripts/privacy_scan.py`, `git diff --check`) before opening PRs.
- **Keep `serial / contract-first` and `serial-release` Waves single-owner (`0B`, `0C`, `1A`, `1C`, `2A`, `2C`, `3A`, `3C`):** Freezing schemas/ADRs, running live vendor API probes, and cutting PyPI/GitHub releases require one cohesive owner and strict ordering.
- **Dogfood independent review on every PR:** Every builder PR carries its builder provenance trailer and requires green CI plus independent cross-vendor audits and `code-mower/gate` before merge.

### Autonomous Operating Loop

1. **Autonomous wave execution and owner-authorized auto-merge:** Standard bugfix/feature PRs run full local checks, open PRs, trigger independent cross-vendor audits, resolve valid findings, and squash-merge automatically once CI + independent reviews + `code-mower/gate` are green (pruning merged branches and temporary worktrees).
2. **Batched Owner Checkpoints:** Pause for owner input only when (a) a phase's `contract-first` ADR/schema requires approval, (b) external credentials or GitHub App registration are needed, (c) a release tag (`v1.6.2`, `v1.7.0`, `v1.8.0`, `v2.0.0`) is ready to cut, or (d) a reviewer surfaces a genuine policy ambiguity requiring a `CODE_MOWER_DECISION`.

---

## 6. Open Issues And Empirical Unknowns

### Resolved Strategic Decisions (Dec 7, 2026)

- **`#1096` Operator vs. Stateless Merge Bar:** Split `#1096`; ship `#1088` DB-free webhook + polling GitHub App (commit status) + MCP server in `v1.7`; gate Check Run migration and `#1087`/`#1090`/`#1091` on `v1.7` pilot evidence.
- **Phase 0 Validation Spike:** Run a strict 2–3 day contract spike before `v1.7` adapter coding.
- **Billing Posture:** Dual-track (metered cloud default + single Linux ACP container in `v1.7`, scoped per Phase 0 auth verification).
- **Immediate Sequence:** Start Phase 0 immediately (`v1.6.2` fixes + `#1096` ADR + spike).

### Remaining Empirical Unknowns

| Open Unknown | Target Gate | Recommended Resolution Path |
| :--- | :--- | :--- |
| **1. Exact-`HEAD` SHA, Cost Metadata & Devin Bots Attribution** | Phase 0B Spike | Contract-probe Claude Code Review / Approvals, Codex GitHub review, Devin Review API, and Capy Review API on a live repository (require `commit_id == pr.head.sha` verification; fail closed on unbound comments), and verify whether **Devin Bots API v3** exposes per-PR bot/session IDs and ACU spend attribution cleanly for `v1.8` cost accounting. |
| **2. Capy (`capy.ai`) Fit — Builder Lane vs. Overlap** | Phase 0B Spike | Dispatch 2–3 real tasks via Capy and gate the resulting PR with a non-Capy reviewer (Codex/Claude). Confirm whether Capy's review API and thread metadata support calibration. |
| **3. Headless Linux Container Auth (`#1086`)** | Phase 0B Spike | `CLAUDE_CODE_OAUTH_TOKEN` is verified headless in Actions (per-person binding, 2026-12-07). Confirm parity inside the Linux container and verify Codex's headless auth/billing posture; scope the container accordingly. |
| **4. Stateful Operator Go/No-Go (`#1087`/`#1090`/`#1091`)** | Phase 2A Gate | Evaluate real `v1.7` pilot failure modes (multi-round fix loops, cross-repo budget enforcement, duplicate dispatch). Build minimal SQLite/Postgres persistence only if DB-free webhook + polling sweeps hit limits. |
| **5. OSS vs. Commercial Boundary ([Commercial Boundary](commercial-boundary.md))** | Phase 2A Gate | Keep CLI, MCP server, policy engine, merge-bar spec, ACP container, and self-hosted GitHub App Apache-2.0; anchor CodeMower.com in managed GitHub App hosting, hosted metadata Board, cross-org calibration benchmarks, and enterprise controls. |
