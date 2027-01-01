# Bring Your Own Orchestrator, Builders, And Reviewers

- **Status:** Accepted Strategic Direction (2026-12-31; aligns `v4.1.2`–`v4.4.0`
  and Hosted `v2.3.0`)
- **Related:** [ADR: Code Mower MCP Server](adr-mcp-server.md),
  [ADR: Vendor-Independent Agent Coordination Protocol](adr-agent-coordination.md),
  [Current State And Roadmap](current-state-and-roadmap.md),
  [Architecture](architecture.md),
  [Security Threat Model (`code-mower`)](SECURITY.md)

## 1. Guiding Principle & Six-Role Trust Boundary

> *"The user owns the engineering work. Orchestrators, builders, reviewers and
> execution environments are interchangeable. Engineering policy, provenance,
> independent verification and delivery history persist across them."*

Code Mower treats AI harnesses, model providers, and sandboxes as replaceable
roles around durable Git and GitHub artifacts rather than binding state to one
IDE, chat thread, or vendor runtime.

| Role | Scope & Examples | Authority & Continuity Invariant |
| --- | --- | --- |
| **Human Owner** | Requirements, architecture sign-off, waivers, protected-path approvals, merge intent | Exclusive `CODE_MOWER_DECISION` and policy-override authority (`decisions.py`, `codemower.com`) |
| **Orchestrator** | Grok Bot, Claude Duet, ChatGPT Dot, Meta Muse, Gemini Agent, Antigravity, Devin, T3 Code, Codex, future MCP/CLI agents | Plans, dispatches, and inspects readiness; **no specific IDE or orchestrator required** |
| **Builder** | Single-vendor implementer per branch, worktree, and PR | Writes code, runs focused checks, stamps `CODE_MOWER_BUILDER:<vendor>`; excluded from self-audit |
| **Independent Reviewer** | Author-excluded peer lanes (`codex`, `claude`, opt-in `antigravity_cli`) | Audits exact `head_sha` diffs against `.code-mower/policy.yml` and `docs/SECURITY.md`; cannot waive or merge |
| **Code Mower Cloud Gate** | Deterministic control plane (`src/code_mower/github_app/`) | Enforces exact-HEAD Check Runs, author-exclusion, `pr_size`, protected-path holds, and `code-mower/gate` |
| **Execution Environment** | Local clones/worktrees, SSH worker host, ephemeral/cloud sandboxes, CI runners | Supplies compute and isolated checkouts; holds zero independent governance authority |

**Handoff continuity invariant:** Switching or restarting an **Orchestrator**
never transfers builder, review, merge, or owner authority, and **never
requires changing the Builder** when the underlying implementation assignment
is unchanged.

## 2. Codebase Reconciliation

Reconciling `src/code_mower/` against this direction confirms a solid
deterministic verification core paired with focused cross-clone gaps and
redundant legacy local choreography.

### Existing Strengths (Keep & Build On)

- **Cloud Gate (`src/code_mower/github_app/`):** 6-layer acyclic reconciler
  pipeline (`reconciler.py`, `gate_evaluator.py`, `gate_decisions.py`,
  `steward.py`, `audit_dispatch.py`, `owner_and_fix_ops.py`) enforcing
  `.code-mower/policy.yml`, exact-HEAD Check Runs, and `owner/*` wildcards.
- **Exact-HEAD Provenance & Authority:** `builder_lineage.py` (800 LOC),
  `github_builder_evidence.py` (131 LOC), `decisions.py` (1,138 LOC), and
  `review_authority.py` (310 LOC) verify single-vendor lineage,
  author-exclusion, and owner decisions.
- **Read-Only Stdio MCP Foundation (`mcp_server.py`, 1,129 LOC):** 5 legacy v1
  tools (`audit_verdict_get`, `gate`, `calibration_report`, `doctor`,
  `policy_summary`) ready to evolve onto the locked `schema_version: "1.0"`
  contract in [ADR: Code Mower MCP Server](adr-mcp-server.md).
- **Single-Working-Copy Lease:** `session_lease.py` (547 LOC) and
  `file_locks.py` (191 LOC) serialize concurrent local orchestration within one
  Git checkout.
- **Deliberation & Fleet Ops:** Standalone `council.py` (465 LOC) provides
  zero-config multi-model design reviews; `doctor_fleet.py` (550 LOC) and
  `upgrade_fleet.py` (1,125 LOC) keep fleet posture and pins healthy.

### Key Gaps

1. **Cross-clone / multi-worktree visibility:** Registered clone inventory in
   `~/.config/code-mower/fleet.json` plus `mower_check_overlap` and
   `mower_work_in_progress`.
2. **Pre-commit coordination:** Avoiding duplicate or colliding dispatches
   across independent clones/orchestrators before a PR exists.
3. **Provenance vs. Authority separation:** Separating declared authorship from
   cryptographic actor separation when builders share ambient owner credentials.
4. **Portable `Needs You` consumption:** Exposing exact-HEAD blockers and
   passive `next_action` owner links via `mower_needs_you` in any harness.
5. **Minimal external orchestrator / Council It handoff:** Carrying accepted
   design context into implementation without building a new task tracker
   (complemented for asynchronous peer asks by
   [ADR: Vendor-Independent Agent Coordination Protocol](adr-agent-coordination.md)).

### Frozen Legacy Modules (Scheduled Retirement)

- **Legacy `.code-mower/work-orders` / `work_orders.py` (1,872 LOC):**
  **Frozen now**; superseded by external orchestrators, lightweight Git/MCP
  state, and PR-bound Cloud Gate tracking. Scheduled for retirement after the
  compressed `v4.2.0` Observe MCP dogfooding pilot passes.
- **Legacy local Board (`board*.py`, 6 modules), `supervisor*.py` (6 modules),
  and `operator_store.py` (618 LOC):** **Frozen now**; local choreography is
  largely superseded by Cloud Gate, `codemower.com` v2, and cross-harness MCP.
  Board remains a supported user journey until the compressed `v4.2.0` Observe
  MCP dogfooding pilot passes. **Do not build another general-purpose task
  database.**

## 3. Pre-Commit Coordination Gap Analysis

| Option | Mechanism | Cross-Clone Visibility | Operational Overhead | Verdict |
| --- | --- | --- | --- | --- |
| **(A) Create-only remote branch reservation** | Atomic create-if-absent ref creation via GitHub Refs API (`POST /repos/{owner}/{repo}/git/refs`, failing closed with HTTP `422` if the ref already exists, unlike bare `git push` or zero-OID `--force-with-lease` on an identical SHA) using a vendor-independent `cm-claim/<task-id>` claim ref paired with a `<vendor>/<task-id>` implementation branch | High (Git remote refs visible to every clone/host) | Very low (reuses Git + PRs) | **Locked** (optional `v4.3.0` CLI/dispatch helper; never in `v4.2.0` Observe MCP) |
| **(B) Local `session_lease.py`** | `.code-mower/` lock file anchored to one working copy | None across separate clones or workstations | Minimal | Retain for single-checkout safety only |
| **(C) `work_orders.py` / GitHub Issues** | Local JSON store or issue-comment locks | High for Issues; local-only for JSON | High (store drift / issue spam) | **Reject** for pre-commit locking; GitHub PRs remain the delivery record |

Remote branch reservation stays strictly outside `v4.2.0` read-only Observe MCP
and resolves six operational edge cases:

1. **Duplicate dispatch / simultaneous claims:** Neither bare `git push` nor
   zero-OID `--force-with-lease` is strictly create-only when two callers push
   the same `base_sha`. Create the ref via GitHub's Refs API
   (`POST /repos/{owner}/{repo}/git/refs`), which fails closed with HTTP `422`
   whenever the ref already exists. *(**Locked (Owner-Confirmed 2026-12-31):**
   use a vendor-independent `cm-claim/<task-id>` claim ref via the Refs API
   paired with a `<vendor>/<task-id>` implementation branch so simultaneous
   cross-vendor claims fail closed with HTTP `422`; see Section 7.)*
2. **Different task IDs with overlapping paths:** Branch names cannot prevent
   file collisions; pair reservations with `mower_check_overlap` (`planned`
   mode) and optional lightweight claim metadata (reservation commit message or
   draft PR) for intended path hints.
3. **Zero-commit / zero-diff branches beyond base:** Valid either as a ref at
   `base_sha` (`commits_ahead: 0`) or as a zero-diff reservation commit
   (`git commit --allow-empty` keeping `base_sha`'s tree so `commits_ahead: 1`
   and `changed_files: 0`); `mower_work_in_progress` surfaces both fields so
   reviewers and overlap checks never treat a reservation as an active diff.
4. **Stale reservations / abandoned assignments:** `mower_work_in_progress`
   flags `cm-claim/<task-id>` claim refs (when no paired `<vendor>/<task-id>`
   branch has active commits or an open PR) and `<vendor>/<task-id>` branches
   exceeding `>24h` with zero changed files (zero commits or zero-diff empty
   reservation commit) and no PR (using server/push observation or explicit reservation timestamp rather than
   mutable Git author dates), and `code-mower doctor` / `doctor --fleet` orphan
   checks surface them for owner-approved cleanup—never silent auto-deletion by
   another builder.
5. **Orchestrator restart & handoff:** Claim state lives in Git remote refs,
   surviving orchestrator crashes or host switches without forcing a builder
   vendor swap.
6. **Non-participating builders:** If an external agent skips reservation,
   `mower_check_overlap` still scans open PRs, remote branches, and registered
   clones/worktrees, setting `coverage.complete: false` whenever visibility is
   incomplete.

## 4. Distinguishing Provenance From Authority

Commit trailers (`CODE_MOWER_BUILDER:<vendor>`) and PR labels
(`builder:<vendor>`) establish **declared authorship**, not cryptographic actor
separation, whenever a builder shares ambient owner credentials (shell, `gh`,
Git credentials, or browser sessions). An incremental 3-tier security ladder
closes this gap without breaking solo onboarding:

- **Tier 0 — Solo Shared-Credential (Live today; zero-friction default):**
  Builders share ambient owner credentials while Cloud Gate enforces exact-HEAD
  cross-vendor audits and protected-path holds. Documentation states this
  assurance boundary transparently without disrupting solo setup.
- **Tier 1 — Scoped Builder Credentials (Planned `v4.3.x`–`v4.4.0`):** A
  **separate GitHub machine/bot account** (not an extra PAT under the owner's
  own GitHub login, which still shares GitHub user identity) scoped strictly to
  feature branches and PR creation—blocked from pushing to `main` and excluded
  from `CODE_MOWER_DECISION_AUTHORITIES`—separating builder identity from owner
  decision authority while preserving existing owner-directed decision rules.
  **Locked default:** opt-in for `preset: solo` and default-recommended in
  `code-mower doctor` for `team` and `regulated` presets.
- **Tier 2 — Isolated App-Minted Tokens & Human-Only Approvals (Planned
  `v5.0` / Regulated):** Short-lived, branch-scoped GitHub App installation
  tokens, signed assignment receipts, and human-only OAuth/WebAuthn approval
  channels on `codemower.com`.

## 5. Reconciled Release Sequence & Minimal Handoff Contract

All releases below preserve the locked `schema_version: "1.0"` MCP specification
in [ADR: Code Mower MCP Server](adr-mcp-server.md) without reopening v1 schemas:

- **`v4.1.2`:** Align local `preflight.py` `MAX_PROMPT_DIFF_BYTES` with
  `claude_audit_pr.py` pure-deletion diff summarization so large dead-code
  deletions are summarized rather than blocked.
- **`v4.2.0` (Observe MCP):** Ship strictly read-only, zero-LLM-spend
  `code-mower mcp serve` (`schema_version: "1.0"`), multi-clone `fleet.json`
  registry, `mower_context`, `mower_needs_you`, `mower_fleet_prs`,
  `mower_pr_status`, `mower_check_overlap`, `mower_work_in_progress`, passive
  `mower_fleet_health`, and `mower_insights`.
- **`v4.2.x` (Post-`v4.2.0` Read-Only Agent Coordination):** Add optional
  declarative `agents` routing in `~/.config/code-mower/fleet.json` and
  strictly read-only `code_mower.agentRequest.v1` GitHub comment discovery
  (`mower_agent_inbox`, `mower_request_status`) without reopening `v4.2.0`
  `schema_version: "1.0"` (see
  [ADR: Vendor-Independent Agent Coordination Protocol](adr-agent-coordination.md)).
- **`v4.3.0` (Opt-In Advise & Claim Helper):** Add `--enable-advisory` async
  `mower_preflight`, optional `mower_council` fallback, and `mower_job_status` /
  `mower_job_cancel`; ship an optional create-only remote branch reservation CLI
  helper (outside Observe) plus optional `agentRequest.v1` ack/response CLI
  helpers and transient-vs-stalled escalation heuristics (`v4.3.x`); publish
  Tier 1 scoped-credential guidance and `doctor` assurance reporting.
- **`v4.4.0` / Hosted `v2.3.0` (Post-Phase C2):** Hosted Streamable HTTP
  `/api/mcp`, Tier 1/2 enforcement options, optional read-only Council It
  inbox aggregation, and optional hosted coordination delivery adapters.

### Minimal External Orchestrator / Council It Handoff Contract

Optional JSON or trailer metadata (`code_mower.assignmentHandoff.v1`) lets
external orchestrators and Council It pass design intent cleanly:

```json
{
  "schema": "code_mower.assignmentHandoff.v1",
  "decision_ref": "council-it://decision/123",
  "accepted_draft_sha256": "<optional-sha256>",
  "revision": 2,
  "repo": "owner/repo",
  "base_sha": "<40-hex-sha>",
  "builder_vendor": "codex",
  "task_id": "opaque-task-id",
  "scope_paths": ["src/code_mower/mcp_server.py"],
  "acceptance_criteria": ["Observe tools emit schema_version 1.0"]
}
```

`decision_ref` may reference a Council It ID, `code-mower council` artifact
path, GitHub issue URL, or human spec. **Hard invariant:** accepting a design
memo approves its text only—it **never** authorizes implementation dispatch or
PR merging.

## 6. Compressed Dogfooding Pilot (v4.2.0 Exit Gate)

Validate this workflow over a compressed days-not-weeks pilot on a live
multi-clone secondary fleet repository (private Mac/iOS application repo) plus
disposable failure-injection fixtures (never manufacturing fake production PRs)
as the `v4.2.0` Observe MCP exit gate:

1. **Deliberation in Orchestrator A:** Record an accepted design memo and
   `code_mower.assignmentHandoff.v1` payload in one harness.
2. **Handoff to Orchestrator B:** Resume in a second MCP-capable orchestrator
   without swapping the assigned builder or losing context.
3. **Explicit implementation authorization:** Verify human go-ahead is gated
   separately from accepting the design memo.
4. **Single-vendor isolated branch:** Confirm clean isolated worktree/branch
   execution with `CODE_MOWER_BUILDER:<vendor>` provenance.
5. **Cross-clone overlap check:** Verify `mower_check_overlap` detects local
   staged/unstaged/uncommitted edits across registered `fleet.json` clones.
6. **Independent review & exact-HEAD Cloud Gate:** Merge a real PR gated by
   author-excluded peer lanes and `code-mower/gate` on the exact head SHA.
7. **Portable `Needs You` inbox:** Surface and resolve an owner hold via
   `mower_needs_you` and passive `next_action` links from any orchestrator.
8. **Disposable failure drills:** Exercise orchestrator crash recovery,
   stale-SHA rejection, and `coverage.complete: false` fail-safe behavior on
   disposable fixtures.

## 7. Locked Owner Decisions (2026-12-31)

1. **Reservation branch naming & TTL (`v4.3.0`):** Use a vendor-independent
   create-only `cm-claim/<task-id>` claim ref paired with a `<vendor>/<task-id>`
   implementation branch (amended and locked 2026-12-31 below) with a `>24h`
   staleness warning when there are zero changed files and no PR
   (`mower_work_in_progress`) and owner-approved `code-mower doctor --fleet`
   cleanup (never silent auto-deletion).
2. **Legacy module freeze & retirement timing:** Freeze `work_orders.py`,
   `board*.py`, `supervisor*.py`, and `operator_store.py` now, and retire them
   only after `v4.2.0` MCP Observe (`code-mower mcp serve`) passes the
   compressed dogfooding pilot—Board remains a supported user journey until
   then.
3. **Tier 1 credential policy defaults:** Keep Tier 1 scoped builder
   credentials opt-in for `preset: solo` and default-recommended in
   `code-mower doctor` for `team` and `regulated` presets, with existing
   owner-directed decision rules unchanged.

### `v4.3.0` Owner Amendment (Pre-Implementation — Locked, Owner-Confirmed 2026-12-31)

- **Cross-vendor reservation race finding (independent T3 review):** Under the
  initial Decision 1 (`<vendor>/<task-id>` alone), two orchestrators
  simultaneously dispatching the same task to different vendors (for example,
  `codex/<task-id>` and `antigravity/<task-id>`) create distinct Git refs and
  both succeed.
- **Locked (Owner-Confirmed 2026-12-31):** Confirmed and locked
  pre-implementation before `v4.3.0`, amending Decision 1. Separate a
  **vendor-independent create-only claim ref** (`cm-claim/<task-id>` created
  via GitHub Refs API `POST /repos/{owner}/{repo}/git/refs`, failing closed
  with HTTP `422` across *all* vendors) from the **vendor-attributed
  implementation branch** (`<vendor>/<task-id>` carrying
  `CODE_MOWER_BUILDER:<vendor>` provenance), validated by a cross-vendor
  simultaneous-claim golden test where two simultaneous cross-vendor claims
  yield exactly one winner.
