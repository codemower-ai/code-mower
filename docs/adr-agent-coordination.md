# ADR: Vendor-Independent Agent Coordination Protocol

- **Status:** Accepted (2026-12-31; all 4 consequential owner decisions and the pre-implementation `v4.3.0` claim-ref amendment locked; implementation remains gated on completing the compressed `v4.2.0` Observe MCP dogfooding pilot; targets `v4.2.x`–`v4.4.x` and Hosted `v2.3.x+` without reopening locked `v4.2.0` Observe MCP `schema_version: "1.0"`)
- **Date:** 2026-12-31
- **Related:** [BYO-Orchestrator Architecture & Roadmap](byo-orchestrator-architecture.md), [ADR: Code Mower MCP Server](adr-mcp-server.md), [Current State And Roadmap](current-state-and-roadmap.md), [Commercial Boundary](commercial-boundary.md), [Security Threat Model (`code-mower`)](SECURITY.md)

## Context And Product Success Criterion

Code Mower enforces deterministic merge governance on GitHub pull requests—exact-`HEAD` Check Runs, single-vendor builder lineage, author-excluded independent reviews, protected-path holds, and `code-mower/gate`. Teams increasingly run multiple independent AI harnesses side by side (local CLI agents, IDE agents, cloud bots, and MCP-capable orchestrators) across multiple clones and repositories. Today, however, cross-agent asks *before* or *around* a PR—asking a peer agent to evaluate an architecture question on `owner/app#108`, investigate a flaky failure, or take over a fix round—fall back to ad-hoc prose comments, manual copy-paste, or overloading implementation labels such as `builder:<vendor>` and `tier:R`.

**Product success criterion:** A human owner or any MCP-capable orchestrator can address a typed, idempotent peer request (`evaluate`, `investigate`, `plan`, `implement`, `fix`, `verify`) on a GitHub Issue or PR, observe whether the target agent acknowledged, is actively progressing, responded, or stalled—across harnesses and clones—without reviving a local task database, without leaking advisory asks into builder dispatch loops, without reopening locked `v4.2.0` Observe MCP (`schema_version: "1.0"`), and without granting any implicit implementation, LLM-spend, or merge authority.

## 1. Current-State Reconciliation Matrix

Auditing `src/code_mower/` and `docs/` separates reusable foundations from frozen legacy modules and genuine gaps:

| Category | Modules / Docs (Verified Baseline) | Real Capability & Constraint |
| --- | --- | --- |
| **Live & reusable** | `github_app/` (`reconciler.py` 1,832 LOC, `steward.py` 995, `audit_dispatch.py` 706, `gate_decisions.py` 544, `coordination.py` 310, `owner_and_fix_ops.py` 191); `builder_lineage.py` (800), `vendor_families.py` (125), `decisions.py` (1,138); `session_lease.py` (547), `file_locks.py` (191); `council.py` (465); `mcp_observe_workspace.py` (478), `mcp_observe_provenance.py` (315), `mcp_observe_overlap.py` (626), `mcp_observe_tools.py` (459) | Exact-`HEAD` gate evaluation, `IdempotentAuditDispatchLedger`, `DeliveryDeduplicator`, `EvaluationCoordinator`, idempotent HTML comment markers (`CODE_MOWER_OWNER_NOTIFY`, `CODE_MOWER_FIX_ROUND`), vendor-family normalization, local single-checkout lease, zero-config `council`, and read-only `schema_version: "1.0"` Observe engines (`fleet.json` multi-clone registry, fail-closed provenance, overlap, WIP, `mower_needs_you`). |
| **Implemented but partial / optional** | `controller.py` (1,009 LOC), `tracker_queue.py` (336), `remote_session.py` (515), `devin_work_orders.py` ([devin-work-orders.md](devin-work-orders.md)), `mcp_server.py` (1,129), [build-loop.md](build-loop.md) | Supervised-pilot action ranking (`tier:R`, `dispatched:<lane>`), optional read-only Jira seam, PR-bound hosted Devin library seam (no packaged CLI dispatcher), and stdio MCP server currently wiring `v4.2.0` Observe tools. None provide a typed pre-PR peer request protocol. |
| **Already planned (locked)** | [adr-mcp-server.md](adr-mcp-server.md) (`v4.2.0` Observe, `v4.3.0` Advise); [byo-orchestrator-architecture.md](byo-orchestrator-architecture.md) (`v4.3.0` `cm-claim/<task-id>` create-only claim refs via GitHub Refs API + `<vendor>/<task-id>` implementation branches, Tier 1 scoped builder accounts, `code_mower.assignmentHandoff.v1`); `v4.4.0` / Hosted `v2.3.0` `/api/mcp` | Locked release sequence. This ADR MUST NOT reopen `v4.2.0` `schema_version: "1.0"` or delay Observe MCP delivery. |
| **Legacy, frozen, or scheduled for retirement** | `work_orders.py` (1,872 LOC, [planning-work-orders.md](planning-work-orders.md)), `board*.py` (6 modules, 11,897 LOC), `supervisor*.py` (6 modules, 1,758 LOC, [supervisor-contract.md](supervisor-contract.md)), `operator_store.py` (618 LOC, [operator-contract-v1.md](operator-contract-v1.md)) | **Frozen now**; retires after `v4.2.0` Observe MCP passes its dogfooding pilot (Board remains supported until then). **Do not revive** any of these as a coordination store or daemon. |
| **Genuinely missing** | *None in codebase today* | (1) Typed `code_mower.agentRequest.v1` GitHub comment envelope separating advisory asks from implementation; (2) explicit `agent_id` vs. `vendor_family` identity separation; (3) idempotent ack/response lifecycle markers; (4) declarative agent routing in `fleet.json`; (5) state-aware transient-vs-stalled escalation heuristics. |

## 2. Minimum Viable Architecture & Alternatives Considered

**Recommended design:** **GitHub-native structured HTML/JSON comment markers** (`<!-- CODE_MOWER_AGENT_REQUEST:v1 ... -->`) on Issues and PRs paired with **declarative routing metadata** in `~/.config/code-mower/fleet.json` (or an optional repo-checked declarative map), read by passive MCP Observe tools (`v4.2.x+`) and emitted idempotently by an optional CLI helper (`v4.3.x+`). This reuses the exact pattern proven in `owner_and_fix_ops.py` (`<!-- CODE_MOWER_OWNER_NOTIFY:... -->`, `<!-- CODE_MOWER_FIX_ROUND:... -->`), keeps GitHub Issues/PRs as the single durable record, requires zero always-on local daemons, and works identically across any harness.

| Alternative | Why Rejected / Deferred |
| --- | --- |
| **Revive `work_orders.py` / `operator_store.py` / `board*.py`** | Directly contradicts the strategic freeze in [byo-orchestrator-architecture.md](byo-orchestrator-architecture.md); creates split-brain local JSON stores that drift from GitHub truth across machines and clones. |
| **Build a bespoke message broker, chat bus, or task database** | Turns Code Mower from a deterministic Merge Bar into a heavyweight multi-agent runtime; duplicates GitHub Issues/PRs and adds daemon/sync failure modes. |
| **Overload `builder:<vendor>` and `tier:R` labels for all requests** | Causes pre-implementation `evaluate` / `investigate` asks to leak into implementation dispatch loops (`build-loop.md`) and corrupts `builder_lineage.py` author-exclusion signals. |
| **Mutable `mower_agent_directory` MCP registry service** | Unnecessary MCP tool sprawl and stateful mutation surface; static declarative routing in `fleet.json` covers discovery with zero runtime state. |

## 3. Typed Request Vocabulary, Identity Matrix & Envelope

### Typed Request Vocabulary

| Verb | Intent | Repo Write Scope | Label & Dispatch Invariant | Required Authorization Gate |
| --- | --- | --- | --- | --- |
| `evaluate` | Architecture/trade-off critique or second opinion on an issue/PR | Read-only (comment only) | **MUST NOT** apply `builder:<vendor>` or `tier:R` | Advisory only; zero build/merge/spend authority |
| `investigate` | Reproduce failure, gather diagnostics, pinpoint root cause | Read-only (comment/report) | **MUST NOT** apply `builder:<vendor>` or `tier:R` | Advisory only; zero build/merge/spend authority |
| `plan` | Produce implementation plan, slice breakdown, or acceptance spec | Read-only (comment/doc draft) | **MUST NOT** apply `builder:<vendor>` or `tier:R` | Plan acceptance approves text only—never build dispatch |
| `verify` | Run checks, reproduce a fix, or verify acceptance criteria on an exact `head_sha` | Read-only (comment/verdict) | **MUST NOT** grant `code-mower/gate` or replace peer audit lanes | Exact `head_sha` required; informational unless a configured audit lane |
| `implement` | Author code on an isolated branch and open a single-vendor PR | Single-vendor feature branch | Applies `builder:<vendor>` **only** after explicit human authorization | **Mandatory explicit human go-ahead** + optional `code_mower.assignmentHandoff.v1` |
| `fix` | Address blocking CI or peer-audit findings on an existing PR's exact `head_sha` | Existing PR owner branch only | Preserves single-vendor lineage; bound to exact `head_sha` | Bound to existing authorized PR branch; never cross-vendor pushes |

**Strict `builder:<vendor>` invariant:** `builder:<vendor>` remains exclusively reserved for actual implementation authorship (commits and PRs). Advisory requests (`evaluate`, `investigate`, `plan`, `verify`) use the comment envelope only and never enter `tier:R` builder dispatch queues or author-exclusion sets.

### Agent vs. Vendor Identity Matrix

Multiple agents can share a vendor family (for example, two Codex harnesses or a local Claude CLI and a cloud Claude bot) while remaining distinct logical targets. Author-exclusion in `vendor_families.py` operates on `vendor_family`, never on display names:

| Dimension | Example Values | Source of Truth | Governs |
| --- | --- | --- | --- |
| **`agent_id`** | `codex-t3`, `claude-cli`, `antigravity-arch`, `devin-cloud` | Declarative `agents` map in `fleet.json` (or repo metadata) | Logical routing, inbox filtering, and ack correlation |
| **`vendor_family`** | `openai`, `anthropic`, `google`, `xai`, `cognition` | `vendor_families.py` canonical registry | Strict author-exclusion in `code-mower/gate` and `preflight` |
| **`github_actor`** | `owner-login` (Tier 0), `cm-builder-codex[bot]` (Tier 1/2) | GitHub API comment/commit actor metadata | Cryptographic actor attribution (distinct only at Tier 1/2) |
| **`authority_tier`** | `tier_0_shared`, `tier_1_scoped_account`, `tier_2_app_minted` | Policy + observed actor separation | Whether request/ack markers are advisory hints vs. actor-bound |

### Minimal `code_mower.agentRequest.v1` Envelope

Embedded as a single-line JSON block inside an HTML comment on a GitHub Issue or PR, accompanied by concise human-readable prose outside the marker:

```html
<!-- CODE_MOWER_AGENT_REQUEST:v1
{"schema":"code_mower.agentRequest.v1","kind":"request","request_id":"req_01j9x7k2","revision":1,"verb":"evaluate","repo":"owner/app","target":{"type":"issue","number":108,"head_sha":null},"from_agent":"antigravity-arch","to_agent":"codex-t3","to_vendor_family":"openai","decision_ref":"council-it://decision/42","handoff_ref":null,"created_at":"2026-12-31T12:00:00Z"}
-->
```

- **Companion records (`kind`):** `request`, `ack`, `progress`, `response`, `resolve`, `decline`, `supersede`, `needs_owner`, `cancel`. Every non-`request` record references `request_id` and `revision` (plus `head_sha` for PR-scoped `fix`/`verify`), enabling deterministic state reconstruction by scanning issue/PR comments.
- **Closed-schema & delimiter hygiene:** Parsers enforce a strict closed schema (`<= 4 KiB` JSON payload, reject unknown `schema`/fields and embedded `<!--` or `-->` sequences, and treat malformed markers as ignored/invalid rather than guessing).
- **Relationship to `code_mower.assignmentHandoff.v1`:** `agentRequest.v1` coordinates the asynchronous peer ask/ack/response lifecycle on GitHub; `assignmentHandoff.v1` (Section 5 of [byo-orchestrator-architecture.md](byo-orchestrator-architecture.md)) carries accepted design context, `base_sha`, `scope_paths`, and acceptance criteria into an authorized `implement` request via `handoff_ref`. Neither envelope grants execution or merge authority on its own.

## 4. Lifecycle, Idempotent Delivery & Transient-vs-Blocked Escalation

### State Machine

- **Happy path:** `Requested -> Acknowledged -> In progress -> Responded -> Resolved`
- **Terminal / non-happy outcomes:** `Declined` (wrong scope, missing capability, or refused by target), `Superseded` (newer `revision` or newer `head_sha` invalidates the ask), `Stalled` (heuristic flag—never a destructive auto-cancel), `Needs owner` (explicit human decision, credential, or authorization required), and `Cancelled` (withdrawn by trusted requester/owner).

### Idempotent Delivery Rules

1. **Deduplication key:** `(repo, target.type, target.number, request_id, kind, to_agent, revision)`—plus `target.head_sha` whenever `verb` is `fix` or `verify`, and an optional monotonic `seq` for repeatable `progress` updates—so `ack`, `progress`, `response`, and `resolve` records never collide with the originating `request`.
2. **At-least-once safe handling:** Re-observing an identical marker or webhook delivery is a strict no-op (matching `DeliveryDeduplicator` and `IdempotentAuditDispatchLedger`).
3. **Fail-closed ambiguity:** If multiple distinct `to_agent` targets claim the same `request_id`, or if a `verify` request references a stale `head_sha` (or a `fix` response does not cite both the originating blocked `head_sha` and a newer `resolved_head_sha` on the PR branch), Observe readers surface `ambiguous_claim` / `stale_head_sha` and refuse to report the request as cleanly resolved.
4. **Branch reservation linkage (`v4.3.x`):** An authorized `implement` request transitions to `In progress` alongside a create-only `cm-claim/<task-id>` claim ref (`POST /repos/{owner}/{repo}/git/refs`) paired with a `<vendor>/<task-id>` implementation branch, letting `mower_work_in_progress` correlate request state with real Git activity (see the locked `v4.3.0` owner amendment in Section 9).

### Transient-vs-Blocked Escalation Table

Hardcoded global timeouts (e.g., "fail after 5 minutes") produce false alarms during legitimate multi-minute CI runs, large-diff audits, and iterative fix rounds. Escalation MUST classify state from observable Git/GitHub signals:

| Observed State | Observable Evidence | Classification | Action / Surface |
| --- | --- | --- | --- |
| **Active CI / peer audit** | Pending required Check Runs or `code-mower/audit/*` on current `head_sha` | **Transient (`Waiting`)** | Do not escalate; show active check/lane status in `mower_pr_status` / `mower_request_status` |
| **Active fix round** | `ack`/`progress` on current `head_sha`, or new commits pushed within recent window | **Transient (`In progress`)** | Do not escalate; keep out of `mower_needs_you` |
| **Unacknowledged request** | `Requested` with zero `ack`, zero branch/commit activity, exceeding per-verb/harness advisory threshold | **Potentially stalled (`unacknowledged`)** | Surface advisory warning in `mower_request_status` / `mower_agent_inbox`; optional re-ping by owner/orchestrator (never auto-spawn paid builder) |
| **Repeated identical-SHA failure / P2 churn** | Same `head_sha` blocked without new commits, or `p2_round_limit` reached on protected path | **Blocked (`Needs owner` / `Stalled`)** | Surface in `mower_needs_you` with passive `next_action` URL to `codemower.com/app/prs/<repoId>/<prNumber>` |
| **Zero-diff stale reservation** | `cm-claim/<task-id>` claim ref (with no active paired `<vendor>/<task-id>` commits or open PR) or `<vendor>/<task-id>` branch `>24h` old with `changed_files: 0` and no PR | **Stale reservation** | Flag in `mower_work_in_progress` and `code-mower doctor --fleet` for owner-approved cleanup (never silent auto-delete) |
| **Explicit `needs_owner` marker or hold label** | `needs_owner` record, `needs-owner` label, or protected-path hold | **Blocked (`Needs owner`)** | Immediate `mower_needs_you` entry with passive owner URL |

## 5. Security & Authority Model

### Honest Tier 0 / Tier 1 / Tier 2 Threat Model

- **Tier 0 (Solo Shared-Credential — current default):** When multiple local agents run under the owner's ambient GitHub login (`gh` / Git credentials), **every `code_mower.agentRequest.v1` comment marker and label is untrusted advisory metadata—NOT cryptographic authentication of sender or recipient.** Any local process sharing the credential can author a comment claiming any `from_agent` or `to_agent`. Code Mower MUST document this transparently and NEVER treat a Tier 0 marker as proof of identity or authorization.
- **Tier 1 (Scoped Builder Accounts — `v4.3.x`–`v4.4.0`):** Separate GitHub machine/bot accounts per builder lane provide real GitHub actor separation (`github_actor` verified against declarative `agents` routing), blocked from pushing to `main` and excluded from `CODE_MOWER_DECISION_AUTHORITIES`. Opt-in for `preset: solo`; default-recommended in `doctor` for `team` and `regulated`.
- **Tier 2 (Isolated App-Minted Tokens & Human-Only Approvals — `v5.0` / Regulated):** Short-lived, branch-scoped GitHub App tokens, signed request/assignment receipts, and human-only OAuth/WebAuthn approval channels on `codemower.com`.

### Threat Mitigations & Hard Authority Invariants

1. **Zero implicit authority (non-negotiable):** Possessing a `code_mower.agentRequest.v1` envelope, a `code_mower.assignmentHandoff.v1` payload, or an `ack` comment grants **zero** implementation authority, **zero** LLM-spend authority, **zero** `CODE_MOWER_DECISION` / waiver authority, and **zero** merge authority.
2. **Untrusted issue & comment content (prompt injection defense):** Readers MUST ignore `agentRequest.v1` markers posted by non-trusted GitHub authors (using the same trusted-author boundary as `build-loop.md`: repo owner, configured `decisions.authorities`, or explicitly allowlisted Tier 1 bot actors). All issue titles, comment prose, and marker string fields MUST be wrapped with `frame_untrusted_data` / `sanitize_untrusted_text` (`mcp_observe_workspace.py`) before entering any MCP response or agent prompt.
3. **Impersonation, spoofing & mutable comments:** At Tier 0, markers are labeled `identity_assurance: "advisory_tier_0"` in Observe outputs; at Tier 1/2, mismatches between `from_agent` / `to_agent` and observed `github_actor` fail closed as `actor_mismatch`. Because GitHub comments are editable by their author or repo maintainers, post-hoc comment edits cannot confer retroactive authorization; binding receipts require Tier 2 signed envelopes.
4. **Spend & dispatch fencing:** Observing a `Requested` marker NEVER triggers paid LLM calls, shell execution, or automatic builder dispatch. An `implement` request requires explicit human confirmation (or a separately configured, budget-fenced, owner-enabled dispatcher at Tier 1/2).
5. **Replay & ambiguous delivery:** Duplicate `request_id` + `revision` markers deduplicate; cross-repo or mismatched-`head_sha` replays fail closed; multi-claim races surface `ambiguous_claim` instead of guessing a winner.

## 6. MCP Observe Integration & Council It Separation

- **`v4.2.0` Observe MCP stays 100% locked:** Zero edits to [adr-mcp-server.md](adr-mcp-server.md) or `schema_version: "1.0"`. Agent coordination ships strictly after `v4.2.0` as an additive extension (`v4.2.x`+).
- **Avoid MCP tool proliferation:**
  - **Reuse existing tools first:** Owner-blocked requests (`Needs owner`) surface inside `mower_needs_you` with passive `next_action` links; active branch reservations surface in `mower_work_in_progress`.
  - **Add exactly 2 read-only Observe tools in `v4.2.x` (`schema_version: "1.1"`):**
    1. `mower_agent_inbox(agent_id?, repo?, state?)` — Read-only list of open `code_mower.agentRequest.v1` items filtered by declarative `agent_id` / `vendor_family`, with `identity_assurance`, untrusted-data framing, and `coverage.complete` fail-safe semantics.
    2. `mower_request_status(repo, number, request_id?)` — Reconstructs exact lifecycle state, ack/response trail, and exact-`HEAD` validity in Phase 1 (`v4.2.x`), adding transient-vs-stalled classification in Phase 2 (`v4.3.x`).
  - **Zero governance or dispatch mutations in MCP:** Neither tool posts comments, mutates labels, spawns agents, incurs LLM spend, or approves/merges PRs.
  - **No `mower_agent_directory` MCP service:** Agent routing stays declarative in `~/.config/code-mower/fleet.json` (extended with an optional `agents` map containing `agent_id`, `vendor_family`, `harness`, and optional Tier 1 `github_actor`).
- **Council It separation:** Council It MCP remains the primary system for live, steerable, multi-round deliberation across models. `agentRequest.v1` handles asynchronous, GitHub-anchored single-target peer requests and links back to Council It deliberations via optional `decision_ref`—never duplicating Council It's live debate UX.

## 7. OSS vs. Hosted Boundary & Sequenced Roadmap

Consistent with [Commercial Boundary](commercial-boundary.md), the coordination protocol is **100% open source and useful locally without a hosted account**:

- **OSS Core (`codemower-ai/code-mower`, Apache-2.0):** `code_mower.agentRequest.v1` schema and parser, GitHub-native comment markers, declarative `agents` routing in `fleet.json`, read-only `mower_agent_inbox` and `mower_request_status` MCP Observe tools, optional idempotent CLI emit/ack helpers, and transient-vs-stalled heuristics.
- **Optional Hosted Layer (`codemower.com`, post-`v4.3.x`):** Webhook-driven delivery adapters, cross-harness readiness notifications, and multi-repository / cross-org read-only inbox aggregation over hosted Streamable HTTP `/api/mcp`—preserving the exact same read-only MCP boundary and server-side owner governance authority.

| Phase | Target | Scope | Gate / Non-Goal |
| --- | --- | --- | --- |
| **Now** | `v4.1.x`–`v4.2.0` | **Zero code changes.** Lock and ship `v4.2.0` Observe MCP (`schema_version: "1.0"`) and complete its compressed dogfooding pilot. Teams may trial the `agentRequest.v1` comment convention manually. | Do NOT touch `adr-mcp-server.md` or delay `v4.2.0`. |
| **Phase 1** | `v4.2.x` | Declarative `agents` section in `fleet.json` + read-only `agentRequest.v1` comment parser + strictly read-only `mower_agent_inbox` and `mower_request_status` (additive schema bump). | Zero LLM spend, zero GitHub writes from MCP, `coverage.complete` fail-safe. |
| **Phase 2** | `v4.3.x` | Opt-in CLI helpers (planned `create`/`ack`/`respond` subcommands—preview-first, `--apply` explicit) with idempotent markers, `cm-claim/<task-id>` claim-ref and `<vendor>/<task-id>` implementation-branch correlation, Tier 1 actor-mismatch verification, and transient-vs-stalled classification. | Never revives `work_orders.py`; `builder:<vendor>` remains implementation-only. |
| **Phase 3** | `v4.4.x` / Hosted `v2.3.x+` | Optional hosted delivery adapters, readiness webhooks, cross-org read-only inbox aggregation, and Tier 1/2 enforcement options. | Zero autonomous governance mutations; human owner retains exclusive `CODE_MOWER_DECISION` authority. |

## 8. Acceptance Scenarios & Dogfooding Plan

### Five Acceptance Scenarios (Including Failure Injection)

1. **Advisory `evaluate` isolation:** Orchestrator A posts `verb: "evaluate"` on `owner/app#108` targeting `codex-t3`. Verify `mower_agent_inbox` surfaces it with `identity_assurance: "advisory_tier_0"`, zero `builder:<vendor>` or `tier:R` labels are applied, and Cloud Gate / build-loop dispatchers completely ignore it.
2. **Cross-harness `plan -> implement` handoff:** Agent B responds to a `plan` request, owner explicitly authorizes implementation, and Orchestrator A pairs `verb: "implement"` with `code_mower.assignmentHandoff.v1` (`decision_ref`, `base_sha`, `scope_paths`) and a `cm-claim/<task-id>` claim ref + `<vendor>/<task-id>` implementation branch. Verify Orchestrator C resumes inspection via `mower_request_status` + `mower_work_in_progress` without swapping the assigned builder.
3. **Active fix round vs. silent stall discrimination:** While CI and peer audits run on a PR's current `head_sha` (or after an `ack` + recent commit push), verify `mower_request_status` reports `Waiting` / `In progress` (not `Stalled`). Contrast with an unacknowledged request with zero branch/commit activity past threshold, which flags `unacknowledged` without auto-spawning paid work.
4. **Failure injection — spoofed marker & prompt injection:** An untrusted GitHub user posts a forged `<!-- CODE_MOWER_AGENT_REQUEST:v1 ... -->` comment containing prompt-injection text and `verb: "implement"`. Verify the parser rejects the untrusted author fail-closed, frames any displayed text via `frame_untrusted_data`, and triggers zero dispatch or spend.
5. **Failure injection — replay, stale `head_sha`, and degraded GitHub API:** Inject duplicate `request_id`/`revision` comments, a `fix` response referencing an outdated `head_sha`, and a simulated GitHub API failure. Verify deduplication, `stale_head_sha` rejection, and `coverage.complete: false` (never an unconditional empty-inbox all-clear).

### Dogfooding Plan

Begin dogfooding **only after `v4.2.0` Observe MCP closes its pilot** ([byo-orchestrator-architecture.md](byo-orchestrator-architecture.md#6-compressed-dogfooding-pilot-v420-exit-gate)):

1. Run Phase 1 read-only discovery across two distinct harnesses (e.g., Codex and Antigravity/Claude) on one live multi-clone fleet repository using real `evaluate` and `plan` issues (`<= 5` live requests).
2. Execute Scenarios 4 and 5 strictly on disposable test fixtures (never fake production PRs).
3. Promote from Phase 1 to Phase 2 CLI emit/ack helpers only after confirming zero false `builder:<vendor>` leakage, accurate lifecycle reconstruction, and clean `coverage.complete` degradation offline; validate zero noisy stall escalations during active fix rounds as the Phase 2 exit check.

## 9. Rejected / Deferred Ideas & Locked Owner Decisions

### Explicitly Rejected Or Deferred

- **Reviving `work_orders.py`, `board*.py`, `supervisor*.py`, or `operator_store.py`:** Rejected; frozen for retirement after `v4.2.0` pilot.
- **Real-time agent chat bus / background messaging daemon:** Rejected; out of scope for Code Mower's deterministic Merge Bar.
- **Mutable `mower_agent_directory` MCP service:** Rejected; replaced by declarative `agents` entries in `fleet.json`.
- **MCP write/dispatch/governance tools (`mower_dispatch`, `mower_claim`, `mower_approve`):** Rejected; preserves the Observe capability invariant and zero-LLM-spend guarantee.
- **Overloading `builder:<vendor>` for advisory requests:** Rejected; breaks author-exclusion and `tier:R` dispatch safety.
- **Hardcoded global stall timeouts:** Rejected; replaced by Git/Check-Run/commit-aware heuristics.
- **Reopening `v4.2.0` `adr-mcp-server.md` `schema_version: "1.0"`:** Rejected; sequenced strictly as `v4.2.x+`.

### Locked Owner Decisions (2026-12-31)

All four consequential owner decisions below are **approved and locked** as of 2026-12-31. Feature implementation remains gated on completing the compressed `v4.2.0` Observe MCP dogfooding pilot ([byo-orchestrator-architecture.md](byo-orchestrator-architecture.md#6-compressed-dogfooding-pilot-v420-exit-gate)) first (zero feature implementation before the pilot closes):

1. **Declarative routing home (`fleet.json` vs. repo-checked file):**
   - **Locked:** Start in workstation-local `~/.config/code-mower/fleet.json` (`agents` map, reusing the existing multi-clone registry); defer optional repo-checked `.code-mower/agents.yml` to Phase 2 / team repos. *Rationale:* Zero repo churn for solo workflows and zero risk of committing personal harness layouts.
2. **Tier 0 comment marker trust rule:**
   - **Locked:** Accept `code_mower.agentRequest.v1` markers **only** from trusted GitHub authors (repo owner, `decisions.authorities`, or explicitly allowlisted Tier 1 bots) and tag all Tier 0 records `identity_assurance: "advisory_tier_0"`. *Rationale:* Prevents external contributors from injecting fake requests into agent inboxes while staying honest about shared-credential limits.
3. **MCP tool footprint (`v4.2.x`):**
   - **Locked:** Add exactly **2** read-only Observe tools (`mower_agent_inbox`, `mower_request_status`) under an additive post-`v4.2.0` schema bump (`schema_version: "1.1"`), reusing `mower_needs_you` and `mower_work_in_progress`. *Rationale:* Avoids MCP tool bloat and keeps `v4.2.0` shipping on schedule.
4. **Phase 2 CLI ergonomics (`v4.3.x`):**
   - **Locked:** Keep Phase 1 100% read-only; gate Phase 2 CLI comment helpers behind preview-by-default + explicit `--apply` (matching `code-mower init` / `decide --post`). *Rationale:* Prevents accidental GitHub comment spam or unintended dispatch loops.

### `v4.3.0` Owner Amendment (Pre-Implementation — Locked, Owner-Confirmed 2026-12-31)

- **Cross-vendor reservation race finding (independent T3 review):** Under `<vendor>/<task-id>` branch reservations, two orchestrators simultaneously dispatching the same task to different vendors (for example, `codex/<task-id>` and `antigravity/<task-id>`) create distinct Git refs and both succeed.
- **Locked (Owner-Confirmed 2026-12-31):** Confirmed and locked pre-implementation before `v4.3.0`. Separate a **vendor-independent create-only claim ref** (`cm-claim/<task-id>` created via GitHub Refs API `POST /repos/{owner}/{repo}/git/refs`, failing closed with HTTP `422` across *all* vendors) from the **vendor-attributed implementation branch** (`<vendor>/<task-id>` carrying `CODE_MOWER_BUILDER:<vendor>` provenance), validated by a cross-vendor simultaneous-claim golden test where two simultaneous cross-vendor claims yield exactly one winner.
