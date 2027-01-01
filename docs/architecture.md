# Architecture

Code Mower is a local-first Python CLI paired with a zero-workflow Hosted Cloud
Gate (`github_app/`) and self-hosted audit worker daemons (`code-mower worker`).
It coordinates supervised AI builder and cross-vendor reviewer lanes, enforces
exact-HEAD merge gates from `.code-mower/policy.yml`, and can optionally upload
sanitized metadata to CodeMower.com.

## Product Boundaries

Code Mower owns:

- zero-workflow repository policy (`.code-mower/policy.yml`) and optional
  threat-model context (`docs/SECURITY.md`);
- participant and role selection, operating briefs, work orders, local session
  leases, and recovery state;
- strict single-vendor builder provenance (`CODE_MOWER_BUILDER:<vendor>`) and
  author-exclusion enforcement;
- self-hosted worker execution, structured verdicts bound to the exact PR head,
  effort-tier routing, and fail-closed P2 convergence/graduation;
- Hosted Cloud Gate reconciliation (`code-mower/gate`), PR stewarding
  (CI-failure comments and behind-base branch updates), and opt-in squash
  auto-merge;
- fleet diagnostics (`doctor --fleet`), worker lifecycle (`worker service`,
  `worker smoke`), and rolling upgrades (`upgrade --fleet`);
- calibration, lane-promotion evidence, and local reports; and
- explicit context, tracker, and cloud-data boundaries.

Provider products still own their models, authentication, execution sandboxes,
usage charges, and product-specific sessions. GitHub remains authoritative for
pull requests, checks, and merge state. Selecting a provider does not grant it
review or merge authority.

## Core Concepts

- **Participant:** a selected product identity such as Claude, Codex, or Devin.
- **Provider transport:** the CLI, API, GitHub app, or manual handoff used for a
  participant's specific job.
- **Orchestrator:** the hosting agent by default; coordinates assignments,
  evidence, reviews, and recovery.
- **Builder:** the single writer for one branch.
- **Reviewer lane:** a provider plus trigger, prompt/lens, verdict contract, and
  merge posture.
- **Context provider:** a source of approved bounded evidence. It is separate
  from participant roles.
- **Session:** a local operating brief, selected participants, optional work
  item/context association, and single-orchestrator lease.
- **Calibration corpus:** known-clean, known-blocked, or subtle-risk cases used
  to measure reviewer usefulness.
- **Builder experiment:** a source-free measurement record for an authoring
  attempt and its review/merge outcome.
- **Cloud bundle:** an inspectable export that uploads only after an explicit
  command.

## Runtime Shape

```mermaid
flowchart LR
  Dev["Developer / Builder Agent\n(preflight + CODE_MOWER_BUILDER)"] -->|PR push| GH["GitHub Repository\n(.code-mower/policy.yml + docs/SECURITY.md)"]
  GH -->|Signed webhooks + 60s poll| Gate["Hosted Cloud Gate (Railway)\ngithub_app/ 6-layer pipeline + SQLite"]
  Gate -->|Publish code-mower/gate\n& PR steward comments| GH
  Gate -->|Queue lease + short-lived\nread-only clone token| Worker["Self-Hosted Audit Worker\n(macOS gui/uid or Linux)"]
  Worker -->|Isolated CLI audit\nCodex / Claude / Antigravity| Adapters["Provider Adapters\n(effort tiers + threat model)"]
  Adapters -->|Signed /audit-verdicts\n& worker_heartbeat / lane_health| Gate
  Dev -->|Day-2 Ops & Design Review| Fleet["CLI: doctor --fleet\nupgrade --fleet / council"]
  Fleet -->|SSH / launchd or systemd| Worker
  Fleet -->|/livez & /readyz| Gate
  Dev --> Local["Local Board, Calibration & Reports"]
  Local -->|Explicit opt-in upload| Cloud["CodeMower.com v2.1.0 Metadata"]
  Gate -->|Opt-in metadata-only /api/ingest\n& HMAC /api/internal/gate/events| Cloud
```

Since `v4.1.0` (current `v4.2.0`), repositories need only `.code-mower/policy.yml` (and optional
`docs/SECURITY.md`) — zero copied GitHub Actions audit workflows (pure
docs/notes repos without CI can opt into `ci_required: false` via
`code-mower init --no-ci-required`, while code repos can scaffold a minimal
SHA-pinned starter workflow via `code-mower init --with-starter-ci`). The Hosted
Cloud Gate reads `.code-mower/policy.yml` exclusively with versioned SQLite
caching, supports `owner/*` wildcard allowlists with per-PR `ContractError`
isolation, accepts authenticated S2S `POST /internal/decisions` requests
(`CODE_MOWER_GATE_S2S_SECRET` HMAC-SHA256) for 1-click web owner
approvals/waivers, filters verified self-echo webhooks, debounces concurrent CI
bursts (`github_app/debounce.py`), and runs an acyclic **6-layer
`src/code_mower/github_app/` pipeline**:
(1) `runtime.py` (shared locks/caches, `policy_lock -> checkpoint_lock`),
(2) `gate_evaluator.py` + `gate_decisions.py` (pure gate evaluation, Check Run
attestation, `ci_required: false` handling while keeping failing/pending CI
blocking, verified `builder:external-bot` for `dependabot[bot]`/`renovate[bot]`,
`decisions.py` repeatable `--waive` & `--resolves protected_path|pr_size|test_integrity`,
preset-aware P2 convergence with `solo=2`),
(3) `snapshot_builder.py` (read-only PR snapshot, control-plane decisions &
peer verdict collection),
(4) `steward.py` (CI comments, behind-base updates, opt-in squash auto-merge),
(5) `audit_dispatch.py` + `pr_comments.py` (exact-HEAD worker lease dispatch,
Check Runs, rolling blocked-findings comments), and
(6) `poller.py` + slimmed `reconciler.py` (`~1,832 LOC`) (ETag polling,
rate-limit scheduling, and fail-open `gate_events.py` / `cloud_telemetry.py`
streaming of PR context plus signed `worker_heartbeat` / `lane_health` to
CodeMower.com). On the CLI, `doctor_fleet.py` (`550 LOC`) delegates to
`fleet_legacy_scan.py`, `fleet_repo_checks.py`, and shared `fleet_exec.py`,
`upgrade.py` (`139 LOC`) is `--fleet`-only with `PATH` CLI shadowing
verification, `provider_templates.py` centralizes provider template resolution,
and `council.py` runs zero-config multi-model reviews.

## Package Layout

```text
src/code_mower/
  cli.py                         top-level 13-command core CLI (lazy subcommand dispatch, 16ms import)
  onboarding_v2.py, policy_spec.py  zero-workflow init (--with-starter-ci / --no-ci-required) & .code-mower/policy.yml schema
  preflight.py                   local advisory cross-vendor preflight (180s / 900s, temp-worktree cleanup)
  council.py                     zero-config multi-model design & roadmap council (blind R1 + synthesis + R2)
  decisions.py, decide_wait.py   turnkey code-mower decide (--waive, --resolves protected_path|pr_size|test_integrity, --post --wait)
  github_app/                    v4.1 6-layer acyclic Hosted Cloud Gate (runtime, gate_evaluator,
                                 gate_decisions, snapshot_builder, steward, audit_dispatch,
                                 pr_comments, poller, slimmed reconciler ~1,832 LOC, webhook,
                                 debounce, gate_events, cloud_telemetry, worker_api incl. S2S
                                 /internal/decisions, client, state_store, owner/* wildcards)
  worker.py, worker_service.py   self-hosted audit worker daemon (worker-state.json identity,
                                 hardened bare-mirror cloning, lane_health probing & LaunchAgent gui/<uid>)
  worker_drain.py, worker_upgrade.py  durable drain/resume & rolling worker updates
  doctor.py, doctor_fleet.py     local & decomposed fleet checks (550 LOC; compact table, --worker-host)
  fleet_exec.py                  shared fleet/worker exec, atomic secret-env I/O, plist, SSH, probe & smoke helpers
  fleet_legacy_scan.py, fleet_repo_checks.py  legacy workflow scan & per-repo fleet checks
  fleet_gh_api.py                extracted GitHub API retry & query helpers for fleet diagnostics
  fleet_health_checks.py         Cloud Gate & worker health verification helpers
  fleet_web_metadata.py          web release-facts drift verification
  provider_templates.py          centralized provider template registry & resolution
  upgrade.py, upgrade_fleet.py   --fleet-only Day-2 fleet upgrade orchestration with PATH CLI shadowing check
  self_update.py                 pipx/uv self-update with PyPI Simple-index retry & UV_NO_CACHE refresh
  effort_tier.py, threat_model.py  path-scoped effort routing & docs/SECURITY.md injection
  p2_cap.py, p2_graduation.py, p2_gate_bridge.py  preset-aware P2 convergence (solo=2) & issue logging
  provider_runners/, *_audit_pr.py  isolated checkouts & Codex/Claude/Antigravity/Devin adapters
  session.py, work_orders.py, board.py  local session leases, work orders & Board UI
  context_*.py, tracker_*.py     protected context packets & guarded GitHub/Jira trackers
  calibration/, cloud.py         calibration reports & opt-in sanitized cloud exports
tests/                           modular unit, GitHub App (5 modules), privacy, and release-hygiene (4 modules) tests
scripts/                         fail-closed CI scope classifier, 3-way sharded test runner, privacy & release tools
docs/                            canonical guides, supporting docs & frozen release records
```

Shared provider-runner modules implement stable mechanics such as isolated PR
checkouts, subprocess cleanup, verdict artifacts, and GitHub posting. Provider
adapters retain authentication, sandbox, prompt, parser, and API differences.
The goal is one role contract, not identical vendor mechanics.

## Session And Participant Contract

Participant selection is independent from role and merge authority. A session
stores normalized participants and host identity. Repository configuration and
the reviewer registry decide which transports and review policies apply.

One local working copy can have one mutating orchestrator lease. One PR branch
can have one writer. These are different controls: the session lease prevents
two orchestrators from coordinating the same working copy, while the branch
rule prevents a reviewer or second builder from changing the owner's branch.

Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity
(owner-directed) are qualified session hosts in `v4.2.0` (with live PR-context
and worker-heartbeat telemetry). Other host
identities can receive the same brief and telemetry shape, but Code Mower does
not claim execution parity until the relevant transport and recovery behavior
are qualified. See [Participants And Sessions](sessions.md).

## Review And Merge Contract

Reviewers consume the PR diff and task/context contract, not the builder's raw
transcript. Structured verdicts bind to the exact PR head. When required
context is selected, they also bind to the current context input revision.

The Hosted Cloud Gate evaluates only exact-HEAD Check Run verdicts from trusted
publisher apps (strictly excluding the PR's builder vendor, while recognizing
verified `builder:external-bot` PRs without excluding AI peer lanes) and
automatically ignores stale verdicts whenever the PR head SHA changes — without
generated label-clearing workflows. The repository gate combines current trusted verdict evidence with
`.code-mower/policy.yml` policy and owner-attributed decisions
(`code-mower decide`). A reviewer starts informational unless its
repository-specific known-clean and known-blocked evidence supports promotion.

The private [Devin review adapters](devin-review-parity.md) normalize local CLI
and hosted v3 evidence over the existing remote lifecycle. Both remain
informational and revalidate the current head and context before consumption.

## Context Contract

Context connections are private machine state. Repository configuration stores
only a generic connection alias and policy. Packets retain bounded evidence,
citations, provenance, expiry, and integrity metadata in a protected local
store.

The provider adapter may fetch or authorize evidence, but the common Code Mower
packet, delivery, attachment, and review contracts decide how it enters a work
order or review. Every delivery reauthorizes. Context providers gain no role or
tracker authority. See [Context Provider Contract](context-provider-contract.md).

## Tracker Contract

`code_mower.trackerWorkItem.v1` normalizes a bounded work item. GitHub Issues is
the default. Jira Cloud is opt-in; queue reads and all writes use Code Mower's
REST transport. Writes require both repository configuration and an explicit
apply command and are revalidated against live scope. Connected Atlassian MCP
can enrich local reading but cannot authorize a mutation. See
[Work Tracker Data Contract](tracker-data-contract.md).

## Local And Cloud Boundary

Local runners hold source, diffs, credentials, worktrees, prompts, raw provider
output, and private context. The Board reads redacted local/GitHub metadata and
serves on loopback. It does not upload data.

Cloud export is a separate explicit operation, while optional Cloud Gate
`reviewer_run` telemetry (`github_app/cloud_telemetry.py`) is opt-in and
fail-open. Default uploads exclude source, raw diffs, raw model transcripts,
raw stdout/stderr, auth output, issue body text, credentials, and private
context. Provider verdict artifacts and cloud events pass Code Mower-owned
schema and privacy validation before posting or upload. See
[Cloud Data Contract](cloud-data-contract.md).

## First-Run Flow

```mermaid
flowchart TD
  A["Install pinned package\n(code-mower==4.2.1)"] --> B["code-mower init --preset team --apply"]
  B --> C["Commit .code-mower/policy.yml\n& docs/SECURITY.md"]
  C --> D["code-mower app create\n(1-click GitHub App + Railway)"]
  D --> E["code-mower worker pair --apply\n(macOS or Linux daemon)"]
  E --> F["code-mower smoke & doctor --fleet"]
  F --> G["Open PR with CODE_MOWER_BUILDER:<vendor>"]
  G --> H["Cloud Gate dispatches cross-vendor peer audits\n& publishes code-mower/gate"]
```

Optional Coworker context, additional participants (such as Antigravity on
private repositories), Jira, and CodeMower.com cloud sharing are independent
additions.

## Release Validation

From a contributor checkout:

```bash
scripts/dev-python -m venv .venv
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/python -m ruff check .
.venv/bin/python -m unittest discover -s tests
.venv/bin/python scripts/privacy_scan.py
.venv/bin/python scripts/smoke_easy_mode.py \
  --code-mower-bin .venv/bin/code-mower --json
.venv/bin/python scripts/fresh_clone_rehearsal.py \
  --repo-url . --ref HEAD --python .venv/bin/python --json
git diff --check
```

Package-index publication and live provider campaigns are separate release
checks. See [Public Release Checklist](public-release-checklist.md) and
[Release Qualification](release-qualification.md).
