# Code Mower

Code Mower adds a supervised operating layer around AI coding agents. It helps
teams give one builder ownership of a change, obtain independent reviews on the
current pull-request head, recover stalled work, and measure which builder and
reviewer combinations are useful on their own codebase.

Code Mower is supervised-pilot, bring-your-own-agent-loop software.
It is not a drop-in unattended merge gate. Humans still own credentials,
repository policy, reviewer promotion, and exceptional decisions.

<!-- code-mower:release-facts:start -->
This source defines Code Mower `v4.3.0`, with package spec
`code-mower==4.3.0`. Confirm the release tag on GitHub Releases and the package
version on the selected index before using an index install command; source version
and publication state are separate facts.
Python 3.12 or newer is required.
See the [release notes](https://github.com/codemower-ai/code-mower/blob/main/docs/v430-release-notes.md)
and [qualification contract](https://github.com/codemower-ai/code-mower/blob/main/docs/v430-qualification.md).
<!-- code-mower:release-facts:end -->
Historical v1.4.x artifacts and qualification records remain unchanged.
The v1.4.2 release did not claim the bounded hosted Devin canary tracked by
[#951](https://github.com/codemower-ai/code-mower/issues/951); that result is
not claimed by its immutable qualification record.

Documentation on `main` follows the source on `main`. For an installed
release, read its immutable versioned guide. After v4.3.0 publication, use the
[`v4.3.0` guide](https://github.com/codemower-ai/code-mower/blob/v4.3.0/docs/try-in-10-minutes.md).
Confirm the tag and package exist before using pinned install commands.

## What Code Mower Adds

You can run Claude Code, Codex, Devin, or another coding agent directly. Code
Mower supplies the shared workflow around them:

- one orchestrator and one writer per branch;
- provider-neutral work orders, handoffs, status, and recovery;
- independent, structured reviews bound to the current PR head;
- repository-specific calibration before a reviewer gains merge authority;
- local reports for quality, latency, cost, interventions, and outcomes;
- setup diagnostics for provider auth, GitHub permissions, and private-repo
  Actions cost; and
- optional, explicitly authorized organizational context and metadata sharing.

The default setup is deliberately small: Claude Code and Codex. Additional
participants are opt-in and keep their own execution, privacy, cost, and
promotion requirements.

### What's New In v4.3.0

- **Agent Coordination Phase 2 (`claim_refs.py`, `agent_request_cli.py`; #1754, #1757, #1760, #1761).** Ships vendor-independent create-only `cm-claim/<task-id>` claim refs and `code-mower claim`, preview-by-default `code-mower agent-request` helpers with `--apply` and fail-closed `--human-authorized` gates, and paired stale-claim warning suppression in `mower_work_in_progress`.
- **Observe MCP inbox, overlap & transient-vs-stalled escalation hardening (#1755, #1762, #1766).** Prioritizes open inbox threads with bounded cursor pagination and sanitized per-repo diagnostics in `mower_agent_inbox`, clarifies empty-diff guidance in `mower_check_overlap`, and classifies transient vs stalled waits with owner-hold gate wording and audit rerun ordering.
- **Release runbook & readiness cleanup (#1763, #1764).** Retires legacy Step 16 `cloud board-snapshot` readiness checks, tests, and PyPI runbook documentation.

<!-- code-mower:historical:start -->
### What's New In v4.2.2

- **Legacy Retirement Phases 1–3 (`~50,338` net LOC removed; #1725–#1728, #1730–#1732, #1734, #1736–#1740, #1742–#1747, #1749–#1751).** Retires and deletes frozen supervisor, operator, work-orders, and board modules, CLI subcommands, CI jobs, tests, and docs while decoupling retained code.
- **Agent Coordination Phase 1 & Observe MCP hardening (#1733, #1735, #1741).** Adds `agent_requests.py` request parsing, lifecycle reconstruction, and fleet agents registry plus read-only `mower_agent_inbox` and `mower_request_status` MCP Observe tools, and hardens Observe coverage counts, draft/waiting reconciliation, and insights summaries.
- **Managed Reviewer replay endpoint & `#1748` productivity/CLI fixes (#1729, #1752).** Ships read-only `POST /tasks/evaluate-replay` in `managed_reviewer/server.py` and resolves spend scorecard aggregation, zero-count fallback, and safe LaunchAgent cleanup.

### What's New In v4.2.1

- **Observe MCP & Managed Reviewer hardening sweep (#1714, #1715, #1716, #1717, #1721, #1722).** Fixes all 22 P2 findings across `#1695`, `#1697`, `#1698`, `#1699`, `#1703`, `#1705`, and `#1708` — hardening worktree `gitdir`/`commondir` containment, `O(n)` PEM redaction, MCP roots invalidation and `openWorldHint`, Cloud Gate Check Run/findings trust, streamed overlap checks, exact-SHA WIP reservations, and strict `origin/HEAD` policy resolution.
- **Trust-invariant P1 audit rubric & release-renderer hygiene (#1713).** Locks the 7 core trust invariants as mandatory non-graduating `P1` blockers across every audit rubric and extends `scripts/render_release.py` to `SECURITY.md` and `docs/v2-zero-workflow-onboarding.md`.
- **Stateless Managed Reviewer Cloud Run server, Phase 0 decoupling & locked ADRs (#1710–#1712, #1718–#1720, #1723).** Ships the split-privilege `managed_reviewer/` HTTP server and non-root Dockerfile, decouples retained modules and context CLI/prepare (`context_work_order.py`) from frozen legacy modules (Phase 0 D1–D3), and locks the `v4.3.0` claim-ref amendment and roadmap docs.

### What's New In v4.2.0

- **Observe-only Cross-Harness MCP Server (#1691, #1693, #1696, #1701, #1704, #1706).** Wires 8 read-only `schema_version: "1.0"` Observe tools (`mower_context`, `mower_needs_you`, `mower_fleet_prs`, `mower_pr_status`, `mower_check_overlap`, `mower_work_in_progress`, `mower_fleet_health`, `mower_insights`) onto `code-mower mcp serve` with workspace discovery, multi-clone `fleet.json` overlap/WIP inventory, and fail-closed provenance plus base-ref reviewer eligibility.
- **OSS dual-vendor `managed_reviewer/` scaffold (#1694, #1700, #1702).** Adds API-only ephemeral PR diff collection, dual-vendor OpenAI/Anthropic routing adapters, and HMAC-SHA256 signed evidence envelopes with replay-window verification.
- **Local `preflight.py` deletion parity, Decision Card UX & locked ADRs (#1684–#1690, #1692, #1707).** Summarizes pure deleted files within local `preflight.py` diff budgets, ships harness-aware Decision Card UX in global `agent sync-rules` and `AGENT_RULES.md`, and locks the MCP, BYO-Orchestrator, and agent coordination ADRs.

### What's New In v4.1.1

- **Fleet upgrade hardening & pure-deletion `pr_size` exemption (#1678, #1680).** Hardens `upgrade --fleet` PATH-probe, `uv` receipt, `pip --user`, and installer symlink checks (closes `#1665`), exempts verified pure file deletions from the `pr_size` guardrail, and summarizes deleted-only files in oversized Claude audit diffs.
- **Deterministic worker identity, `/readyz` isolation & installation sync webhooks (#1681, #1682).** Uses a deterministic per-host+install `worker_id` (no stale heartbeats on restart), isolates quarantined single-PR `ContractError` failures from `/readyz`, and emits HMAC-signed `code_mower.gateInstallationSync.v1` payloads to `/api/internal/gate/sync-installation` for wildcard and installation webhooks.
- **Audit decision-marker & severity-sorting fixes + docs sync (#1677, #1679).** Stops flagging valid `CODE_MOWER_DECISION` comments as P3 when authorities are unset, sorts P0–P2 blocking findings ahead of P3s before every cap/truncation, and syncs active docs and roadmap with v4.1.0.

### What's New In v4.1.0

- **Zero-legacy v4.1 purge & `fleet_exec` consolidation (#1666, #1669, #1670, #1671, #1673, #1674, #1675).** Consolidates fleet exec/SSH/plist/probe helpers into `fleet_exec.py` and removes `~38,250` net LOC across legacy `tools/` mirrors, `templates/lanes/`, `runners.py`, `doctor_checks/github_actions*`, `self_hosted_runner.py`, v1 `adoption.py`, `migration.py`, `package*.py`, and `code-mower-package-manifest.json`, with standalone `python -m code_mower.release_readiness`.
- **Owner-wildcard allowlists, S2S web decisions & `ci_required` (#1663, #1667, #1668).** Supports `owner/*` Cloud Gate allowlists with poll-loop `ContractError` isolation, adds authenticated S2S `POST /internal/decisions` for 1-click web owner approvals/waivers, and adds optional `ci_required: false` plus missing-CI starter workflow guidance in `code-mower init`.
- **Bare-mirror resilience & fleet/config hygiene (#1626, #1658, #1659, #1660, #1661, #1662, #1664).** Hardens large-repo bare mirror cloning (600s timeout, atomic staging, corrupt-mirror cleanup) and `/api/ingest` 12-key receipt tests, fixes telemetry ingest ack + `#1652` config bugs, verifies `PATH` CLI shadowing in `upgrade --fleet`, relies on `preset: solo` `p2_round_limit=2`, and retires `calibration-bench.yml` and `antigravity-shadow-audit.yml`.

### What's New In v4.0.0

- **Zero-legacy Cloud Gate v4.0 & 6-layer acyclic pipeline (#1636–#1656).** Removes `~6,950` net LOC of legacy Actions attestation, commit-status audit fallbacks, v1 policy parsing, thin-caller workflow generation, and shell lexers (`upgrade.py` `1,403 → 139 LOC`, `agent_rules.py` `1,948 → 140 LOC`); decomposes `doctor_fleet.py` (`1,843 → 549 LOC`) and `github_app/reconciler.py` (`4,933 → 1,692 LOC`) into acyclic `runtime.py`, `gate_evaluator.py`, `snapshot_builder.py`, `steward.py`, `audit_dispatch.py`, `pr_comments.py`, and `poller.py`.
- **Zero-config multi-model council (#1635).** `code-mower council` auto-discovers local lanes (`claude`, `codex`, `antigravity`, optional `grok`) for Blind Round 1 → Chair synthesis + Open Disagreements → Round 2 P0/P1 critique with no extra API keys or servers.
- **Solo ergonomics, external bots & live worker telemetry (#1632, #1633, #1634, #1638, #1646, #1653, #1654).** Lowers `preset: solo` `p2_round_limit` and single-lane convergence to `2`, adds `--resolves test_integrity` and permanent Rule 9/10 sync, adds `builder:external-bot` provenance for verified Dependabot/Renovate PRs, streams PR context + signed `worker_heartbeat` + `lane_health` telemetry, and hardens PyPI retries, preflight cleanup, CI catalog dedup, and adaptive large-diff Codex audits.

### What's New In v3.7.0

- **All three v3.6.0 graduated P2 follow-ups resolved (#1624, #1625, #1628).**
  Enforces strict-subset `/api/ingest` and legacy receipt validation in
  `cloud_client/operations.py` with 24h catalog throttling docs (closes
  `#1614`), verifies shared-head peers, binds coalesced delivery IDs, and
  enforces `gate_events.py` lane allowlist and wire-schema validation (closes
  `#1617`), and fixes partial-heartbeat transitions and truncated verdict
  count/telemetry persistence across `fleet_heartbeat.py`, `worker.py`, and
  `github_app/worker_api.py` (closes `#1616`).
- **Governance UX & fleet diagnostics (#1622, #1623).** Adds repeatable
  `--waive` support in a single `code-mower decide` comment (`decisions.py`,
  `tools/decisions.py`) and clarifies `doctor --fleet` hybrid `cloud_app`
  `version_pin` diagnostics.
- **Modular decomposition & posture sync (#1621, #1623, #1627).** Extracts
  `fleet_gh_api.py` from `doctor_fleet.py`, extracts steward CI summary and
  auto-merge helpers from `github_app/reconciler.py` into
  `github_app/steward.py`, and syncs live v3.6.0 posture and v3.7.0 priorities.

### What's New In v3.6.0

- **Cloud Gate internal evaluation & PR lifecycle events (#1613).** Adds
  opt-in, fail-open, metadata-only `github_app/gate_events.py` emitting
  `code_mower.gateEvent.v1` evaluation and PR lifecycle events to
  `codemower.com` `/api/internal/gate/events`.
- **Governance UX & telemetry deduplication (#1611, #1619).** Adds `--wait`
  (`--wait-timeout` / `--wait-interval`) to `code-mower decide --post` via
  `decide_wait.py` to wait for `code-mower/gate` on the exact head SHA, and
  deduplicates `provider_catalog_snapshot` uploads with deterministic UUIDv5
  IDs and a 24h local TTL throttle.
- **Retry hardening & v3.5.0 P2 follow-ups (#1610, #1612).** Hardens
  `self_update.py` PyPI propagation lookups and `doctor_fleet.py` `gh api`
  calls with bounded retries, and resolves all three v3.5.0 graduated P2
  follow-ups across `decisions.py`, `cloud_telemetry.py`, `worker.py`, and
  `fleet_heartbeat.py` (closes `#1604`, `#1605`, `#1606`).
- **Modular decomposition & posture sync (#1609, #1615, #1618).** Extracts
  fleet upgrade orchestration to `fleet_thin_upgrade.py`, extracts P2 follow-up
  helpers from `github_app/reconciler.py` to `github_app/gate_decisions.py`,
  and syncs live v3.5.0 posture, architecture, and roadmap docs.

### What's New In v3.5.0

- **Cloud Gate `reviewer_run` telemetry (#1603).** Adds opt-in, fail-open
  Cloud Gate → CodeMower.com `reviewer_run` telemetry
  (`github_app/cloud_telemetry.py`, gated on `CODE_MOWER_CLOUD_ENDPOINT` +
  `CODE_MOWER_CLOUD_TOKEN`) with worker verdict metadata forwarding.
- **Upgrade resilience, persistent worker identity & P2 follow-ups (#1599, #1601, #1607).**
  Hardens `self_update.py --refresh` (`UV_NO_CACHE=1`/retry), persists
  `~/.local/state/code-mower/worker-state.json`, and resolves short-hostname
  domain collisions in `worker_service.py` (closes `#1585`); resolves
  `fleet_heartbeat.py` worker-mode recovery edge cases (closes `#1581`); and
  hardens `github_app/debounce.py` backpressure retries, pending-key cap, and
  coalesced queue cleanup (closes `#1586`).
- **Turnkey decisions, shared-workstation rules & isolation (#1594, #1597, #1598).**
  Adds `code-mower decide --pr <N> --resolves <protected_path|pr_size>` and
  broadens `scripts/render_release.py` doc coverage, adds Shared-Workstation
  Rule 8 (`agent_sync_rules.py` + `devin-bot/playbook.md`) and read-only
  stale-base warnings in `preflight.py`, and isolates Devin post-review
  verification from disposable checkout git files.
- **Modular decomposition & release parity (#1593, #1595, #1600, #1602).**
  Extracts `github_app/gate_decisions.py` and `fleet_thin_upgrade.py`, requires
  CodeMower.com point-release parity verification, and aligns architecture,
  Slack posture, and roadmap docs.

### What's New In v3.4.0

- **CI velocity, 45x cold CLI module import & test de-monolithing (#1577, #1582, #1583, #1588, #1589, #1590, #1591).**
  Defers 55 eager subcommand imports in `cli.py` (`740ms` → `16ms` cold import),
  broadens fail-closed `scripts/classify_ci_scope.py` with honest `cli.py` lazy
  boundary edges, shards Python 3.12 unit tests 3-way with LPT balancing (~3x
  faster PR CI), and splits monolithic `tests/test_github_app.py` (9.6k LOC) and
  `tests/test_release_hygiene.py` (8.5k LOC) into cohesive feature modules.
- **Webhook storm resilience & Cloud Gate decomposition (#1572, #1579, #1587).**
  Suppresses verified self-echo `code-mower/gate` status and non-terminal CI
  webhooks, adds bounded trailing-edge commit-SHA webhook debouncing
  (`github_app/debounce.py`, 5s async default with `max_wait` cap and
  backpressure admission), and extracts stateless models to `github_app/models.py`.
- **Fleet upgrade reliability, ops UX & isolation (#1575, #1578, #1580, #1584).**
  Normalizes `worker_id` hostname drift and adds `/livez` + authenticated
  `/worker/status` fallback to `upgrade --fleet --skip-cloud-gate`, adds
  `--worker-host` parity to `fleet_heartbeat.py` and compact per-repo summary
  tables to `doctor --fleet`, extracts `fleet_health_checks.py`, and isolates
  the Devin CLI audit lane from PR workspace config and operator `$HOME`.
- **Release automation & tracked P2 follow-ups (#1573, #1576).** Resolves
  `#1557` and `#1568`, enables `--devin` natively in policy v2 doctor checks,
  and extends `scripts/render_release.py` to active supporting docs.

### What's New In v3.3.1

- **macOS `gui/<uid>` Antigravity remote smoke probe (#1564).** Runs macOS SSH
  `antigravity` worker smoke probes inside an ephemeral, isolated `gui/<uid>`
  LaunchAgent (`0600` allowlisted env, fail-closed `launchctl bootout`) when an
  active `gui/<uid>` session is available on the worker host, so
  `code-mower doctor --fleet` verifies configured `codex`, `claude`, and
  `antigravity` lanes over SSH without `--skip-smoke`.
- **CLI hint & active-doc accuracy fixes (#1563, #1565, #1566, #1567, #1570).**
  Replaces remaining obsolete `init` flags in `next_steps.py`, `migration.py`,
  and active docs, aligns `README.md` and fleet docs with the 12-command core
  CLI and `--worker-host`, and tunes repository policy velocity.

### What's New In v3.3.0

- **Preset-aware P2 convergence & 900s Antigravity preflight (#1548, #1549).**
  Tunes `p2_round_limit` defaults by preset (`solo`: `3`, `team`: `4`,
  `regulated`: `6`), adds fail-closed 3-round single-lane P2 convergence once
  `P0=0, P1=0` and independent lanes pass, and defaults Antigravity preflight
  timeouts to `900s` with actionable `--timeout` hints.
- **Unified Day-2 fleet UX & self-update resilience (#1551, #1554, #1560).**
  Unifies `--worker-host` / `fleet.json:worker_host` across `fleet init-config`
  and `doctor --fleet`, adds `--refresh`, `pip --no-cache-dir`, and bounded
  PEP 691 PyPI propagation retry to `code-mower self-update`, and replaces the
  500-PR closed-branch scan cap with targeted per-branch lookups.
- **Probe trust hardening, automated release pins & decomposition (#1544, #1546, #1547, #1550, #1553, #1555, #1556, #1561).**
  Hardens legacy `--probe-runtime` and runner CLI auth probes to trust only
  built-in inputs and allowlisted endpoints, extends `scripts/render_release.py`
  to sync active-doc version pins, extracts `github_app/coordination.py` and
  `fleet_web_metadata.py`, and resolves all 6 `v3.2.0` graduated P2 follow-ups.
<!-- code-mower:historical:end -->

### Core v2.0 Platform Highlights

- **6 Control Knobs** fit in about 20 lines of `.code-mower/policy.yml`
  (`preset`, `blocking`, `lanes`, `gate_publisher`, `protected_paths`, and `budgets`).
  Use `code-mower policy show` to inspect the policy, `code-mower policy validate`
  to check it, and `code-mower policy preview-translate` to preview a conversion
  from existing rules.
- **Zero-workflow Hosted Cloud App.** The App publishes `code-mower/gate`
  without copied control-plane workflows. With `active_pr_ops` enabled, it dispatches
  independent audits. `IdempotentAuditDispatcher` prevents duplicate requests
  and `/audit-verdicts` verifies submissions. Generate `.code-mower/policy.yml`
  with `code-mower init` and upgrade fleets with `code-mower upgrade --fleet`.
- **One-command verification.** `code-mower smoke` seeds a defect and verifies
  its fix offline by default (`red -> fixed -> green`). On a self-hosted worker,
  `code-mower worker smoke` runs provider smoke probes.
- **12 core CLI commands** appear in `code-mower --help` (`init`, `doctor`,
  `policy`, `preflight`, `council`, `app`, `worker`, `upgrade`, `gate`,
  `replay`, `mcp`, and `smoke`). Use `code-mower --help-all` for
  advanced and lazy-loaded integrations such as `slack`, `tracker`,
  `context-graph`, `cloud`, and `calibration`.
- **PR-size guardrails.** `preflight` warns above 75% of the line budget and
  fails closed on oversized PRs. `code-mower agent install-hooks` adds a local
  `pre-push` check. The hosted gate enforces configured `max_pr_lines` and
  `max_pr_files` before dispatching audits.
- **Calibration-earned `auto_approve`** is off by default. Eligibility is
  advisory and requires repository calibration. Protected paths always require
  human approval.

## Start Here

Use the maintained journey for the task you are doing:

1. [Install And Bootstrap](https://github.com/codemower-ai/code-mower/blob/main/docs/install.md) with the supported pipx, uv, or
   contributor path.
2. [Run the first repository setup](https://github.com/codemower-ai/code-mower/blob/main/docs/quickstart.md) and keep the initial
   Claude + Codex reviewer gate manual.
3. For an existing integration, follow the
   [upgrade guide](https://github.com/codemower-ai/code-mower/blob/main/docs/upgrade-existing-repo.md) before copying generated files.
4. Monitor live PR and fleet status through `code-mower mcp serve` (Observe MCP)
   or <https://codemower.com/app> (for historical reference on the retired local
   Board service wrapper, see the
   [service lifecycle guide](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md)).
5. Use [troubleshooting](https://github.com/codemower-ai/code-mower/blob/main/docs/troubleshooting.md) when a check or provider is
   not ready.

For a cloud gate without copied control-plane workflows, follow the
[zero-workflow onboarding guide](https://github.com/codemower-ai/code-mower/blob/main/docs/v2-zero-workflow-onboarding.md).
Preview `code-mower init --preset team` and run `code-mower smoke` locally
before enabling branch protection.

The install guide owns exact package commands. The quickstart owns the first
repository workflow. Supporting runbooks link to those contracts instead of
copying version-sensitive setup blocks.

To inspect representative output before installing, use the
[synthetic calibration example](https://github.com/codemower-ai/code-mower/blob/main/examples/demo-calibration/README.md).

## Participants And Sessions

Initialize zero-workflow repository policy with a preset, then select session
participants when starting a work session:

```bash
code-mower init --preset team
code-mower init --preset team --apply
```

`code-mower init` previews by default. Add `--apply` only when you are ready to
write `.code-mower/policy.yml` (configure reviewer `lanes` there, and pass
additional session participants with `session start --with ...`).

The agent that starts a session is the implicit orchestrator:

```bash
code-mower session start \
  --repo OWNER/REPO \
  --with claude,codex,devin \
  --host codex
```

`session start` saves an operating brief and takes the local single-orchestrator
lease. It does not launch every selected product. The host uses the execution
paths available for each participant and records explicit handoffs where Code
Mower has no automatic transport. Later, from anywhere in the checkout,
`code-mower session show --current` finds the brief the live lease names and
`code-mower session lease show` reports the lease itself; neither changes state.
The default is 12 hours. A later process can renew or release the same session
ID with `session lease renew --session-id SESSION_ID` or `session lease release
--session-id SESSION_ID`; stop its writers before release. Use `session start
--dry-run` or `--no-lease` for read-only work.

Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity (owner-directed)
are qualified for session coordination, telemetry, and the local lease.
Code Mower recognizes Devin, Grok Bot, Muse, and custom hosts for briefs and
provenance. These hosts require an explicit handoff or provider-specific
transport for execution. See
[Participants And Sessions](https://github.com/codemower-ai/code-mower/blob/main/docs/sessions.md) and the
[Provider Matrix](https://github.com/codemower-ai/code-mower/blob/main/docs/provider-matrix.md).

## Optional Organizational Context

The base installation works without an organizational-memory provider. The
optional Coworker integration gives approved Claude, Codex, and Devin roles the same
bounded, cited evidence through an explicitly selected private account. Account
identity and credentials stay outside the repository.

After installing the optional dependencies and connecting an approved account,
the guided path carries one work item through retrieval, builder delivery,
current-head attachment, independent review, and private feedback:

```bash
code-mower session start --repo OWNER/REPO --host codex --work-item EXAMPLE-123
code-mower session context prepare .code-mower/sessions/SESSION.json
code-mower session context deliver .code-mower/sessions/SESSION.json
code-mower session context attach .code-mower/sessions/SESSION.json --pr 42
code-mower session context feedback .code-mower/sessions/SESSION.json \
  --reviewer claude
```

Every delivery and feedback read reauthorizes online. Private evidence and
private review findings must not be copied into tracked files or public logs.
Start with [Optional Organizational Context Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/context-setup.md).

## Roles

- **Orchestrator:** the hosting agent by default; coordinates the work item,
  assignments, evidence, reviews, recovery, and owner actions.
- **Builder:** the only writer for its PR branch.
- **Reviewer:** an independent current-head audit. A builder's own review does
  not satisfy the peer-review requirement.
- **Merge authority:** repository policy. Selecting a participant never grants
  it.
- **Context provider:** supplies approved evidence; it cannot build, review,
  orchestrate, write to the tracker, or merge.

Code Mower records builder provenance for Claude Code, Codex, Cursor-style
hosted builders, Devin, and other authoring lanes. Its generated templates now
support the supervised issue-to-merge loop end to end, with provider-specific
adapters handling product differences.

## What Calibration Does And Does Not Prove

The generated starter corpus proves that the command and report paths work. It
does not prove that a reviewer should gate merges.

Bootstrap a draft from recent repository history:

```bash
code-mower calibration auto-discover \
  --repo OWNER/REPO \
  --last-n 20 \
  --output .code-mower/draft-calibration-corpus.json
```

Review every proposed disposition. Promote a lane only after known-clean and
known-blocked evidence satisfies the
[lane promotion policy](https://github.com/codemower-ai/code-mower/blob/main/docs/lane-promotion-policy.md).

## Local Status And Live Visibility

`lanes status` is the concise terminal view. For live agent and operator
visibility, configure `code-mower mcp serve` in your MCP client (Observe MCP,
stdio server) or open the hosted web dashboard at <https://codemower.com/app>.
The legacy local Board CLI has been retired in favor of Observe MCP and
<https://codemower.com/app>:

```bash
code-mower lanes status --repo OWNER/REPO
code-mower productivity report --repo OWNER/REPO
```

Observe MCP and the hosted dashboard replace the retired local Board workflow
(which previously rendered the owner queue and local reviewer verdict history
and spend/latency on a loopback-only local server with redacted local paths
and no automatic uploads). For historical reference on the retired persistent
macOS service wrapper, see
[Board Service Lifecycle](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md).

## Optional Cloud Sharing

The OSS package works without CodeMower.com. Cloud sharing is an explicit,
dry-run-first path for sanitized metadata and selected reports:

```bash
code-mower cloud dogfood --json
```

This command does not upload without `--yes`. Default bundles exclude source code,
raw diffs, model transcripts, raw stdout/stderr, auth output, issue body text,
local secret values, and secrets. See [Cloud Sharing](https://github.com/codemower-ai/code-mower/blob/main/docs/cloud-sharing.md)
and the [Cloud Data Contract](https://github.com/codemower-ai/code-mower/blob/main/docs/cloud-data-contract.md).

## Optional Hosted Slack

v4.3.0 retains the basic Slack control surface introduced in v1.5.0 for one
private workspace and one authorized private, unshared channel. A Code Mower
team administrator opens
**Setup → Manage Slack integration** in the hosted dashboard and completes OAuth
as a Slack workspace administrator. Ordinary hosted setup does not require a
local manifest, Slack app creation, or Slack credentials on the user's machine.

The app requests only the bot `commands` scope. It does not request message or
channel history, posting, files, email, user tokens, Events API subscriptions,
Socket Mode, or an organization-wide install. An administrator binds exact
Slack user, repository alias, and private-channel identities before users can
run `/codemower help`, `start`, `status`, `answer`, or `cancel`. Replies are
requester-private.

Slack is an authenticated request surface, not an agent or authority. The
qualified supervisor reauthorizes execution and owns the provider lifecycle,
independent review, and completion/cancellation evidence. Slack cannot approve
provider permissions, change safe mode, or grant merge authority. Command and
modal text cross from Slack to the hosted service and may be sent to the
configured supervisor/builder for an authorized task; credentials, routing
identifiers, raw payloads, and private bindings are excluded from logs, Board,
cloud exports, and public diagnostics.

App/deployment operators have a separate manifest and redacted readiness path.
See [Optional Slack Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/slack-setup.md)
for both workflows, supported behavior, and the trust boundary.

## Current Capabilities And Limits

| Area | v4.3.0 posture |
| --- | --- |
| Default builders and reviewers | Claude Code + Codex (plus opt-in calibrated Antigravity reviewer lane) |
| Qualified session hosts | Codex, Claude Code, Grok Build (formerly Cursor), and Antigravity (owner-directed) |
| Other session hosts | Devin, Grok Bot, Muse, and custom hosts are recognized for briefs and provenance. Execution requires an explicit handoff or provider-specific transport. |
| Devin | Maintained local builder lane and an exact PR-bound hosted work-order library seam (`code_mower.devin_work_orders`, no packaged CLI command); local review remains informational and Devin is not yet a qualified peer orchestrator |
| Organizational context | Optional Coworker delivery to approved Claude/Codex/Devin/Antigravity roles |
| Work trackers | GitHub Issues by default; Jira Cloud is optional and guarded |
| Forge and merge gate | GitHub |
| Cloud | Optional metadata/report upload; no upload by default |
| Graphify | Optional bounded local repository-graph provider behind the packet contract; no default dependency and no network access for the provider |
| Slack | Optional hosted OAuth and `/codemower` control surface for one private workspace/channel; exact bindings, qualified supervisor, and numeric caps gate work; metadata-only lifecycle summaries require exact hosted capability acceptance |

GitLab, Bitbucket, broad unattended rollout, uncalibrated merge gates, Devin
peer-orchestrator/reviewer parity, a hosted work-order CLI, a required Graphify
dependency, Slack-to-Board links, and rich Slack UX are outside v4.3.0. The current priorities
and boundaries are recorded in
[Current State And Roadmap](https://github.com/codemower-ai/code-mower/blob/main/docs/current-state-and-roadmap.md).

## Optional Repository Context Graph

Graphify's optional bounded provider foundation landed in v1.4.0; its complete
qualified integration, scorecard and query behavior shipped in v1.4.1 and
remain available in v4.3.0. It is separately installed into an operator-owned
environment, explicitly activated, and outside the base dependency set: a
default Claude + Codex install adds no Graphify dependency, no indexer, no
background service, and no watcher.

```bash
code-mower context-graph doctor
code-mower context-graph status --json
```

`context-graph doctor` and `status` are read-only checks; they install and
index nothing. Start with
[Optional Graphify Setup](https://github.com/codemower-ai/code-mower/blob/main/docs/graphify-setup.md) for the acquisition and
ramp-up flow, [Local Repository Graph Lifecycle](https://github.com/codemower-ai/code-mower/blob/main/docs/context-graph-lifecycle.md)
for what a build is allowed to see and where its state lives, and
[Bounded Queries And Context Packets](https://github.com/codemower-ai/code-mower/blob/main/docs/context-graph-queries.md) for the
four questions and the packet contract.

The v1.5.x line includes #1007's bounded 16 MiB provider-manifest reader,
`doc_ref` non-code exclusions, JavaScript/TypeScript related-test conventions
and import relationships, plus parser/runtime/single-worker guidance. #1031 makes search
readiness agree with the installed query reader and preserves usable bounded
partial answers. The accepted `graphifyy==0.9.58` pin is unchanged. Upgrade does
not repair existing graphs: explicitly refresh affected/partial generations,
such as an older partial frontend generation. Inspect
`code-mower context-graph status --json`; a generation it already reports usable
does not need rebuilding. See
[Graphify upgrade guidance](https://github.com/codemower-ai/code-mower/blob/main/docs/graphify-setup.md#v150-compatibility-and-existing-generations).

## Documentation

The generated [documentation index](https://github.com/codemower-ai/code-mower/blob/main/docs/README.md) lists every canonical guide
and identifies supporting and historical material. The maintained user journey
is [install](https://github.com/codemower-ai/code-mower/blob/main/docs/install.md), [first repository setup](https://github.com/codemower-ai/code-mower/blob/main/docs/quickstart.md),
[upgrade](https://github.com/codemower-ai/code-mower/blob/main/docs/upgrade-existing-repo.md), [Board retirement reference](https://github.com/codemower-ai/code-mower/blob/main/docs/board-service-lifecycle.md),
and [troubleshooting](https://github.com/codemower-ai/code-mower/blob/main/docs/troubleshooting.md).

For architecture, sessions, Graphify, Slack, Jira, provider selection, release
operations, and the roadmap, use that index rather than a second hand-maintained
link catalog here. See [Contributing](https://github.com/codemower-ai/code-mower/blob/main/CONTRIBUTING.md), [Support](https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md),
[Security Policy](https://github.com/codemower-ai/code-mower/blob/main/SECURITY.md), and the [Code of Conduct](https://github.com/codemower-ai/code-mower/blob/main/CODE_OF_CONDUCT.md)
for repository participation and support boundaries.

## License

The Code Mower open-source core is licensed under Apache-2.0. Hosted reporting,
managed integrations, private telemetry and benchmark products, enterprise
controls, and support are separate commercial surfaces unless licensed
otherwise.
