# ADR: Code Mower MCP Server

- **Status:** Accepted — `v4.2.0` Observe MVP shipped (`96b6aff2`, [PR #1709](https://github.com/codemower-ai/code-mower/pull/1709)); locks `v4.2.0`, `v4.3.0`, and Hosted `v2.3.0` specification, incorporating T3 Code design review
- **Date:** 2026-12-31
- **Targets:** Local `code-mower mcp serve` (`v4.2.0` Observe, `v4.3.0` Advise) and Hosted `https://codemower.com/api/mcp` (`v2.3.0`)
- **Related:** [Current State And Roadmap](current-state-and-roadmap.md), [Architecture](architecture.md), [Security Threat Model (`code-mower`)](SECURITY.md)

## 1. Context And Goal

Engineering workflows now span multiple MCP-capable coding harnesses—**T3 Code**,
**Claude Code**, **Codex**, **Antigravity**, **Cursor / Grok Build**, and
**Devin**—making per-IDE plugins brittle and fragmenting branch, policy, and
gate context. Code Mower already exposes structured JSON CLI commands and
Hosted Cloud Gate state, but harnesses need one portable, contract-locked MCP
surface.

This ADR locks the complementary boundary across three layers:

- **Execution harnesses** (T3 Code, IDE/CLI agents) own file edits, local tests,
  and development workflows.
- **Council It MCP** owns general-purpose, steerable multi-round deliberation.
- **Code Mower MCP** supplies portable merge-bar context and passive/advisory
  diagnostics while Code Mower remains the deterministic, adversarial **Merge
  Bar** (exact-`HEAD` binding, author-excluded independent review, and policy
  enforcement).

`v4.2.0` evolves the existing `v4.1.x` `code-mower mcp` local verdict/gate
server onto this unified contract; existing `v1` local schemas remain supported
until migrated behind `schema_version: "1.0"`.

## 2. Three-Class Capability And Security Invariant

Every tool belongs to one capability class; autonomous governance is excluded
from MCP v1 by design:

| Class | Default / Release | Permitted Behavior | Forbidden Behavior |
| --- | --- | --- | --- |
| **Observe** | Default (`v4.2.0`) | Read-only metadata, policies, PR/gate status, overlap, WIP, passive diagnostics | LLM spend, code egress, model/arbitrary external processes, background daemons |
| **Advise** | Opt-in `--enable-advisory` (`v4.3.0`) | Async `mower_preflight` and optional `mower_council` fallback with job controls | Auto-fixing commits, mutating PR labels/reviews, bypassing `Observe` caps |
| **Govern** | Unavailable in MCP v1 | Return `next_action: { actor, action, url }` to `codemower.com/app/prs/<repoId>/<prNumber>` | Any `decide`, `waive`, `approve`, `merge`, or policy-mutation tool |

### Governance Boundary And Hard Guardrails

- **No autonomous governance or URL side effects:** MCP exposes zero `decide`,
  `waive`, `approve`, `merge`, or `.code-mower/policy.yml` mutation tools.
  Actionable states return:
  ```json
  { "actor": "owner", "action": "review_and_decide", "url": "https://codemower.com/app/prs/<repoId>/<prNumber>" }
  ```
  Visiting the URL never mutates state; the owner confirms in the web app with
  exact-`HEAD` revalidation, and server-side Cloud Gate retains independent
  enforcement authority.
- **Advise job lifecycle (`v4.3.0`):** Advisory tools stay hidden/disabled unless
  `--enable-advisory` is passed. Runs execute asynchronously with `job_id`,
  `mower_job_status`, `mower_job_cancel`, idempotency keys, explicit timeouts,
  partial-result reporting, and bounded artifact retention.
- **Hard security guardrails:**
  - Server-side repository allowlists and least-privilege hosted read tokens.
  - Untrusted-data framing around PR titles, branch names, commit messages, and
    reviewer findings.
  - Rejection of arbitrary shell commands, env overrides, or executable inputs.
  - Zero workstation absolute paths in hosted API responses or telemetry.
  - Passive-only `mower_fleet_health` (never executes live smoke tests).
  - Strict path containment on all local repository, worktree, and cache reads.

## 3. Protocol And Provenance Contract

- **Tools-first (`tools/list` + `tools/call`):** Every tool returns both
  structured JSON (`schema_version: "1.0"` in `structuredContent`) and concise
  Markdown text with explicit HTTPS links. Resources are optional; Prompts are
  deferred; MCP Roots are used opportunistically for discovery only; Progress
  notifications are an optional enhancement for async `Advise` jobs.
- **Workspace discovery order:** Resolve the active repository in strict
  precedence:
  1. Explicit validated tool argument (`repo` / `workspace_root` within allowed paths)
  2. Negotiated MCP client `roots`
  3. Validated `CODE_MOWER_WORKSPACE_ROOT` environment variable
  4. Unambiguous server current working directory
  5. Structured `missing_workspace` error response with remediation hint
- **Proposed optional harness env conventions:** Harnesses may pass
  `CODE_MOWER_HARNESS`, `CODE_MOWER_WORKSPACE_ROOT`, `CODE_MOWER_BUILDER`, and
  `CODE_MOWER_SESSION_ID` as advisory hints; none grant trust or override Git
  or GitHub truth.
- **Verified provenance (fail-closed):** Responses separate `declared_builder`
  (tool argument or env hint) from `observed_commit_builders` (commit
  `CODE_MOWER_BUILDER:<vendor>` trailers, PR `builder:<vendor>` labels, and PR
  assignments):
  - Conflicting declared vs. observed builder fails closed (`provenance_conflict`).
  - Mixed-builder branches exclude **all** observed author vendors from eligible
    merge reviewers.
  - Builder identity is **never** inferred from a shared `agent.json` file.

## 4. Tool Surface And Multi-Clone Overlap Contract

### `v4.2.0` Observe MVP (`code-mower mcp serve`)

| Tool | Scope | Key Outputs & Invariants |
| --- | --- | --- |
| `mower_context` | Active repo | Repo slug, branch, base ref, resolved `.code-mower/policy.yml` (including baseline protected paths & P2 rules), provenance check, eligible reviewers |
| `mower_needs_you` | Owner queue | Open PRs needing owner action with `next_action` and exact-`HEAD` `P0`–`P2` blockers sorted first |
| `mower_fleet_prs` | Fleet PRs | Cross-repo PR readiness summary; stale-`HEAD` evidence rejected or marked superseded |
| `mower_pr_status` | Single PR | Exact-`HEAD` gate state, lane verdicts, sorted `P0`–`P2` blockers, `next_action` |
| `mower_check_overlap` | Pre/in-flight edits | Advisory path collision check across registered clones, worktrees, branches, and open PRs |
| `mower_work_in_progress` | Cross-repo WIP | Pre-PR local branches/worktrees across registered clones + active remote branches + open PR states |
| `mower_fleet_health` | Passive health | In-process or bounded read-only `doctor --fleet --json --skip-smoke` (never runs live smoke) |
| `mower_insights` | 30-day metrics | Live `gate_evaluations` only (excluding `historical_replay`); separates activity from verified `Blocked -> Ready` fixes, waivers, sample sizes, and telemetry coverage |

- **`mower_check_overlap` contract:** Supports `planned`, `working_tree`,
  `branch`, and `auto` modes (explicit `paths` always takes precedence). Reads
  authorized clone path mappings from `~/.config/code-mower/fleet.json`
  (extended with per-repo `clones` entries keyed by canonical repo / GitHub
  repo ID; never scanning arbitrary directories). Uses bounded read-only
  `git`/`gh` checks to inspect open PRs, unmerged branches, and committed,
  staged, unstaged, untracked, renamed, and deleted files across registered
  clones and git worktrees. Always returns:
  ```json
  "coverage": { "registered_clones": 2, "scanned_clones": 2, "open_prs_checked": true, "complete": true }
  ```
  When `coverage.complete == false`, it **never** reports an unconditional
  all-clear. Results are strictly advisory.
- **`mower_insights` fairness invariant:** Never ranks reviewers on raw
  blocking rate alone; always surfaces verified fix outcomes, sample sizes, and
  telemetry coverage.

### `v4.3.0` Opt-In Advise (`--enable-advisory`)

- `mower_preflight`: Launches bounded async `code-mower preflight` for the
  committed branch and returns `job_id`.
- `mower_council`: Optional fallback wrapper around `code-mower council`
  (`Council It` MCP remains primary for steerable multi-round councils).
- `mower_job_status` / `mower_job_cancel`: Poll bounded partial/final results
  or cancel an active advisory job.

### Hosted Phase C2+ (`codemower.com v2.3.0`)

- Streamable HTTP endpoint at `https://codemower.com/api/mcp` authenticated via
  OAuth 2.1 or scoped team read tokens.
- Reuses identical `schema_version: "1.0"` tool schemas and `Observe`
  guarantees, returning explicit capability flags when local-only filesystem
  checks (working-tree or multi-clone scans) are unavailable in cloud context.

## 5. Acceptance Criteria For `v4.2.0`

Code and protocol criteria marked `[x]` below were verified in `v4.2.0` via
unit tests, stdio JSON-RPC integration tests, and live local multi-clone smoke
checks; the live T3 Code / Codex Observe pilot signed off on `v4.2.1` (Claude
session interoperability in T3 Code remains to be independently verified).

- [x] **T3 Code interoperability (Codex verified on `v4.2.1`; Claude pending):**
  Codex sessions in T3 Code connected cleanly to `code-mower mcp serve` over
  stdio in the `v4.2.1` live Observe pilot (exercising all 8 Observe tools);
  independent verification of Claude sessions in T3 Code via global and
  per-project configs remains pending.
- [x] **Cross-clone overlap detection:** `mower_check_overlap` detects
  overlapping paths across `~/.config/code-mower/fleet.json` clones, git
  worktrees, and open PRs in `planned`, `working_tree`, `branch`, and `auto` modes.
- [x] **Incomplete-coverage fail-safe:** Any unreachable clone, worktree, or
  GitHub query sets `coverage.complete == false` and suppresses any
  unconditional all-clear result.
- [x] **Conflicting-provenance fail-closed:** Conflicting `declared_builder` vs.
  `observed_commit_builders` fails closed, and mixed-builder branches exclude
  all observed author vendors.
- [x] **Stale PR evidence rejection:** Verdicts or findings not matching the PR's
  exact current `head_sha` are never reported as active blockers or passing proof.
- [x] **Zero paid model calls in Observe mode:** Exercising all `v4.2.0` tools
  triggers zero LLM API/CLI calls and zero external inference process spawns.
- [x] **Zero governance mutations:** `tools/list` exposes no `decide`, `waive`,
  `approve`, `merge`, or policy-edit tools, and `next_action` URLs are passive.
- [x] **Graceful offline local fallback:** When `codemower.com` or GitHub APIs
  are unreachable, local `Observe` tools (`mower_context`, local
  `mower_check_overlap`, local `mower_fleet_health`) degrade gracefully with
  explicit offline / incomplete `coverage` status.
